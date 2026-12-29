#import "cors.h"

// Hosted search adapters. ormsearch.vel maps records and reads replies.
// This file owns origins, keys, index prefixes and the write guards.
// Defined in orm_search.m.
BOOL VWSearchOrigin(NSString *origin, BOOL testing);
BOOL VWSearchName(NSString *key);
BOOL VWSearchInteger(id value);
long VWSearchTransfer(NSString *url, NSArray<NSString *> *fields, NSString *ca, NSString *method, NSData *body,
                      NSMutableData *data);

enum { hostedBody = 512 * 1024 };

static NSString *documentKey(id value) {
    if (VWSearchInteger(value)) value = [value stringValue];
    return [value isKindOfClass:NSString.class] && VWSearchName(value) ? value : nil;
}

// Forward object upserts only. Index clears, deletions and other batch actions
// never leave the process, and each objectID must equal the record's own id.
static NSData *algoliaBatch(NSString *value, NSString *action) {
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    NSArray *requests = [input isKindOfClass:NSDictionary.class] && input.count == 1 ? input[@"requests"] : nil;
    if (![requests isKindOfClass:NSArray.class] || !requests.count || requests.count > 100) return nil;
    NSMutableSet *seen = [NSMutableSet set];
    for (NSDictionary *item in requests) {
        NSDictionary *record = [item isKindOfClass:NSDictionary.class] && item.count == 2 &&
                               [item[@"action"] isEqual:action] ? item[@"body"] : nil;
        NSString *key = [record isKindOfClass:NSDictionary.class] ? record[@"objectID"] : nil;
        if (![key isKindOfClass:NSString.class] || ![documentKey(record[@"id"]) isEqual:key] ||
            [seen containsObject:key])
            return nil;
        [seen addObject:key];
    }
    return [NSJSONSerialization dataWithJSONObject:input options:0 error:NULL];
}

// Typesense and Turbopuffer store a text ID. Only document arrays reach
// their bulk endpoints. The caller cannot supply additional command fields.
static NSArray *textRows(NSString *value) {
    NSArray *rows = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 100) return nil;
    NSMutableSet *seen = [NSMutableSet set];
    for (NSDictionary *row in rows) {
        NSString *key = [row isKindOfClass:NSDictionary.class] ? row[@"id"] : nil;
        if (![key isKindOfClass:NSString.class] || !VWSearchName(key) || [seen containsObject:key]) return nil;
        [seen addObject:key];
    }
    return rows;
}

static NSData *typesenseLines(NSString *value) {
    NSArray *rows = textRows(value);
    if (!rows) return nil;
    NSMutableData *lines = [NSMutableData data];
    for (NSDictionary *row in rows) {
        NSData *line = [NSJSONSerialization dataWithJSONObject:row options:0 error:NULL];
        if (!line) return nil;
        if (lines.length) [lines appendBytes:"\n" length:1];
        [lines appendData:line];
    }
    return lines;
}

// Select one full-text attribute explicitly. Querying the first offset+limit
// rows keeps rank order without claiming a total the provider does not return.
static NSDictionary *namespaceRequest(NSString *op, NSString *field, NSString *value,
                                      uint64_t offset, uint64_t limit) {
    if ([op isEqual:@"delete"]) return VWSearchName(value) ? @{@"deletes":@[value]} : nil;
    if ([op isEqual:@"search"]) {
        if (!limit || limit > 100 || offset > 1000 - limit || !value.length || VWUTF8(value).length > 4096)
            return nil;
        return @{@"rank_by":@[field, @"BM25", value], @"top_k":@(offset + limit), @"include_attributes":@(YES)};
    }
    BOOL patch = [op isEqual:@"update"];
    if (!patch && ![op isEqual:@"replace"]) return nil;
    NSArray *rows = textRows(value);
    if (!rows) return nil;
    for (NSDictionary *row in rows) {
        if ((!patch || row[field]) && ![row[field] isKindOfClass:NSString.class]) return nil;
        for (NSString *name in row) if ([name hasPrefix:@"$"]) return nil;
    }
    NSString *command = patch ? @"patch_rows" : @"upsert_rows";
    return @{command:rows, @"schema":@{field:@{@"type":@"string", @"full_text_search":@(YES)}}};
}

// No provider expressions cross the Vela/native boundary. Only accept
// [column, comparison, value] and [column, direction] tuples.
static BOOL fieldName(id field) {
    return [field isKindOfClass:NSString.class] && VWMatch(field, @"[A-Za-z_][A-Za-z0-9_]{0,62}");
}

static NSArray *filterTerms(NSArray *item) {
    if (![item isKindOfClass:NSArray.class] || item.count != 3 || !fieldName(item[0]) ||
        ![@[@"=", @"!=", @">", @">=", @"<", @"<=", @"IN", @"NOT IN"] containsObject:item[1]]) return nil;
    NSString *field = item[0], *op = item[1];
    BOOL key = [field isEqual:@"id"], list = [op isEqual:@"IN"] || [op isEqual:@"NOT IN"];
    BOOL ordered = !list && ![op isEqual:@"="] && ![op isEqual:@"!="];
    NSArray *values = list ? item[2] : @[item[2]];
    if (![values isKindOfClass:NSArray.class] || !values.count || values.count > 100 || (ordered && key)) return nil;
    NSMutableArray *terms = [NSMutableArray array];
    BOOL strings = [values.firstObject isKindOfClass:NSString.class];
    for (id value in values) {
        if (key) {
            // Hosted documents always use text IDs, even for integer SQL keys.
            NSString *identifier = documentKey(value);
            if (!identifier) return nil;
            [terms addObject:identifier];
        } else if (strings != [value isKindOfClass:NSString.class]) {
            return nil;
        } else if (strings) {
            if (ordered || ![value length] || VWUTF8(value).length > 512) return nil;
            [terms addObject:value];
        } else if (VWSearchInteger(value) ||
                   (!list && !ordered && CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID())) {
            [terms addObject:value];
        } else return nil;
    }
    return terms;
}

static id filterClause(NSArray *item, BOOL turbo) {
    NSArray *values = filterTerms(item);
    if (!values) return nil;
    NSString *field = item[0], *op = item[1];
    BOOL list = [op isEqual:@"IN"] || [op isEqual:@"NOT IN"];
    if (turbo) {
        NSString *operation = @{@"=":@"Eq", @"!=":@"NotEq", @">":@"Gt", @">=":@"Gte",
                                 @"<":@"Lt", @"<=":@"Lte", @"IN":@"In", @"NOT IN":@"NotIn"}[op];
        return @[field, operation, list ? values : values.firstObject];
    }
    NSMutableArray *terms = [NSMutableArray array];
    for (id value in values) {
        if ([field isEqual:@"id"]) [terms addObject:value];
        else if ([value isKindOfClass:NSString.class]) {
            // Use Typesense exact literals. Reject literal delimiters,
            // escapes, wildcard matching and boolean separators.
            if ([value rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound ||
                [value rangeOfCharacterFromSet:[NSCharacterSet characterSetWithCharactersInString:@"`\\*|&"]].location != NSNotFound)
                return nil;
            [terms addObject:[NSString stringWithFormat:@"`%@`", value]];
        } else if (VWSearchInteger(value)) [terms addObject:[value stringValue]];
        else [terms addObject:[value boolValue] ? @"true" : @"false"];
    }
    NSString *symbol = list ? ([op isEqual:@"IN"] ? @"=" : @"!=") : op;
    NSString *right = list ? [NSString stringWithFormat:@"[%@]", [terms componentsJoinedByString:@","]] : terms.firstObject;
    return [NSString stringWithFormat:@"%@:%@%@", field, symbol, right];
}

static BOOL validOrders(NSArray *orders) {
    if (![orders isKindOfClass:NSArray.class] || orders.count > 8) return NO;
    NSMutableSet *seen = [NSMutableSet set];
    for (NSArray *order in orders) {
        if (![order isKindOfClass:NSArray.class] || order.count != 2 || !fieldName(order[0]) ||
            ![@[@"asc", @"desc"] containsObject:order[1]] || [seen containsObject:order[0]]) return NO;
        [seen addObject:order[0]];
    }
    return YES;
}

// A replica is a deployment decision. Match both the logical index and
// the complete ordered tuple list. Never synthesize a name from user input.
static NSString *algoliaReplica(NSString *config, NSString *index, NSArray *orders) {
    if (!config.length || VWUTF8(config).length > 65536) return nil;
    NSArray *routes = [NSJSONSerialization JSONObjectWithData:VWUTF8(config) options:0 error:NULL];
    if (![routes isKindOfClass:NSArray.class] || routes.count > 64) return nil;
    NSString *target = nil;
    NSMutableSet *sources = [NSMutableSet set], *replicas = [NSMutableSet set], *seen = [NSMutableSet set];
    for (NSArray *route in routes) {
        if (![route isKindOfClass:NSArray.class] || route.count != 3 ||
            ![route[0] isKindOfClass:NSString.class] || !VWSearchName(route[0]) ||
            !validOrders(route[1]) || ![route[1] count] ||
            ![route[2] isKindOfClass:NSString.class] || !VWSearchName(route[2])) return nil;
        NSArray *pair = @[route[0], route[1]];
        if ([seen containsObject:pair] || [replicas containsObject:route[2]]) return nil;
        [sources addObject:route[0]];
        [replicas addObject:route[2]];
        [seen addObject:pair];
        if ([index isEqual:route[0]] && [orders isEqual:route[1]]) target = route[2];
    }
    return [sources intersectsSet:replicas] ? nil : target;
}

// Flat filter arrays are conjunctions. Only positive membership needs a
// nested OR group. NOT IN becomes one exclusion per value, all required.
static NSDictionary *algoliaQuery(NSDictionary *input, uint64_t offset, uint64_t limit) {
    NSMutableArray *facets = [NSMutableArray array], *numbers = [NSMutableArray array];
    NSUInteger count = 0;
    for (NSArray *item in input[@"filter"]) {
        NSArray *terms = filterTerms(item);
        if (!terms || (count += terms.count) > 1000) return nil;
        NSString *field = [item[0] isEqual:@"id"] ? @"objectID" : item[0], *op = item[1];
        BOOL include = [op isEqual:@"IN"], exclude = [op isEqual:@"NOT IN"];
        BOOL numeric = VWSearchInteger(terms.firstObject);
        NSMutableArray *group = [NSMutableArray array];
        for (id term in terms) {
            if (numeric) {
                if ([term longLongValue] < -4611686018427387LL || [term longLongValue] > 4611686018427387LL)
                    return nil;
                NSString *symbol = include ? @"=" : exclude ? @"!=" : op;
                [group addObject:[NSString stringWithFormat:@"%@ %@ %@", field, symbol, [term stringValue]]];
            } else {
                NSString *value = [term isKindOfClass:NSString.class] ? term : [term boolValue] ? @"true" : @"false";
                if ([value hasPrefix:@"-"]) value = [@"\\" stringByAppendingString:value];
                NSString *negate = exclude || [op isEqual:@"!="] ? @"-" : @"";
                [group addObject:[NSString stringWithFormat:@"%@:%@%@", field, negate, value]];
            }
        }
        NSMutableArray *destination = numeric ? numbers : facets;
        if (include) [destination addObject:group];
        else [destination addObjectsFromArray:group];
    }
    NSMutableDictionary *request = [@{@"query":input[@"q"], @"offset":@(offset), @"length":@(limit),
        @"attributesToRetrieve":@[@"id"], @"attributesToHighlight":@[], @"attributesToSnippet":@[]} mutableCopy];
    if (facets.count) request[@"facetFilters"] = facets;
    if (numbers.count) request[@"numericFilters"] = numbers;
    return request;
}

static NSDictionary *typedInput(NSString *value, BOOL algolia, BOOL turbo, uint64_t offset, uint64_t limit) {
    if (!limit || limit > 100 || offset > (turbo ? 1000 - limit : 1000000)) return nil;
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    if (![input isKindOfClass:NSDictionary.class] || input.count != 3) return nil;
    NSString *words = input[@"q"];
    NSArray *conditions = input[@"filter"], *orders = input[@"sort"];
    if (![words isKindOfClass:NSString.class] || VWUTF8(words).length > (algolia ? 512 : 4096) ||
        (turbo && !words.length) || ![conditions isKindOfClass:NSArray.class] ||
        conditions.count > 16 || !validOrders(orders)) return nil;
    return input;
}

static NSDictionary *typedQuery(NSDictionary *input, BOOL turbo, NSString *target, NSString *fields,
                                uint64_t offset, uint64_t limit) {
    NSString *words = input[@"q"];
    NSArray *conditions = input[@"filter"], *orders = input[@"sort"];
    if (!turbo && orders.count > 3) return nil;
    NSMutableArray *filters = [NSMutableArray array], *sorts = [NSMutableArray array];
    for (NSArray *item in conditions) {
        id clause = filterClause(item, turbo);
        if (!clause) return nil;
        [filters addObject:clause];
    }
    for (NSArray *order in orders) {
        if (!turbo && [order[0] isEqual:@"id"]) return nil;
        [sorts addObject:turbo ? order : [order componentsJoinedByString:@":"]];
    }
    NSMutableDictionary *request = [@{@"offset":@(offset), @"limit":@(limit)} mutableCopy];
    if (turbo) {
        request[@"include_attributes"] = @(NO);
        if (sorts.count) {
            // One ranking expression only. Preserve text matching when
            // ordering by attributes replaces relevance ranking.
            request[@"rank_by"] = sorts.count == 1 ? sorts.firstObject : sorts;
            [filters addObject:@[fields, @"ContainsAnyToken", words]];
        } else request[@"rank_by"] = @[fields, @"BM25", words];
        if (filters.count) request[@"filters"] = filters.count == 1 ? filters.firstObject : @[@"And", filters];
        return request;
    }
    request[@"q"] = words;
    request[@"collection"] = target;
    request[@"query_by"] = fields;
    request[@"include_fields"] = @"id";
    if (filters.count) request[@"filter_by"] = [filters componentsJoinedByString:@" && "];
    if (sorts.count) request[@"sort_by"] = [sorts componentsJoinedByString:@","];
    return @{@"searches":@[request]};
}

// Setup calls never accept a URL, a physical collection name, a wildcard,
// or an arbitrary settings object. Check even direct calls to the native API.
static NSDictionary *setupRequest(NSString *value, BOOL algolia, NSString *target) {
    NSData *data = VWUTF8(value);
    if (!VWValidJSONObject(data)) return nil;
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (algolia) {
        if (input.count != 2) return nil;
        for (NSString *key in @[@"searchableAttributes", @"attributesForFaceting"]) {
            BOOL search = [key isEqual:@"searchableAttributes"];
            NSArray *names = input[key];
            if (![names isKindOfClass:NSArray.class] || names.count > 64 || (search && !names.count) ||
                [NSSet setWithArray:names].count != names.count) return nil;
            for (NSString *name in names) {
                if (![name isKindOfClass:NSString.class]) return nil;
                if (search ? !fieldName(name) || [name isEqual:@"objectID"] :
                    !VWMatch(name, @"filterOnly\\([a-zA-Z_][a-zA-Z0-9_]{0,62}\\)") ||
                    [name isEqual:@"filterOnly(objectID)"]) return nil;
            }
        }
        return input;
    }
    NSArray *fields = input[@"fields"];
    if (input.count != 1 || ![fields isKindOfClass:NSArray.class] || !fields.count || fields.count > 63) return nil;
    NSMutableSet *seen = [NSMutableSet set];
    BOOL searchable = NO;
    for (NSDictionary *field in fields) {
        if (![field isKindOfClass:NSDictionary.class] || field.count != 6) return nil;
        NSString *name = field[@"name"];
        if (!fieldName(name) || [name isEqual:@"id"] || [seen containsObject:name] ||
            ![@[@"string", @"int64", @"bool"] containsObject:field[@"type"]]) return nil;
        [seen addObject:name];
        for (NSString *key in @[@"index", @"facet", @"sort", @"optional"]) {
            id flag = field[key];
            if (!flag || CFGetTypeID((__bridge CFTypeRef)flag) != CFBooleanGetTypeID()) return nil;
        }
        if (![field[@"optional"] boolValue]) return nil;
        if ([field[@"index"] boolValue]) {
            if ([field[@"type"] isEqual:@"string"]) searchable = YES;
        } else if ([field[@"facet"] boolValue] || [field[@"sort"] boolValue]) return nil;
    }
    return searchable ? @{@"name":target, @"fields":fields} : nil;
}

// The server may apply defaults and reorder fields. Require the exact
// collection and field types before reporting a successful creation.
static BOOL createdCollection(NSDictionary *request, NSDictionary *reply) {
    NSArray *fields = reply[@"fields"];
    if (![request[@"name"] isEqual:reply[@"name"]] || ![fields isKindOfClass:NSArray.class] ||
        fields.count != [request[@"fields"] count]) return NO;
    NSMutableDictionary *expected = [NSMutableDictionary dictionary];
    for (NSDictionary *field in request[@"fields"]) expected[field[@"name"]] = field[@"type"];
    for (NSDictionary *field in fields) {
        if (![field isKindOfClass:NSDictionary.class] || !fieldName(field[@"name"]) ||
            ![expected[field[@"name"]] isEqual:field[@"type"]]) return NO;
        [expected removeObjectForKey:field[@"name"]];
    }
    return !expected.count;
}

// The selected provider must have a separate key for the requested role.
static vx_result hosted(NSString *provider, NSString *op, NSString *index, NSString *value, uint64_t offset,
                        uint64_t limit) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    BOOL query = [op isEqual:@"query"], search = query || [op isEqual:@"search"];
    BOOL algolia = [provider isEqual:@"algolia"];
    BOOL turbo = [provider isEqual:@"turbopuffer"];
    if (!(turbo || algolia || [provider isEqual:@"typesense"]) || ![env[@"VELA_SEARCH_PROVIDER"] isEqual:provider])
        return vx_error("Invalid VELA_SEARCH_PROVIDER");
    NSString *prefix = algolia ? @"VELA_ALGOLIA_" : turbo ? @"VELA_TURBOPUFFER_" : @"VELA_TYPESENSE_";
    BOOL setup = [op isEqual:@"setup"];
    if (setup && (turbo || VWCurrent() || offset || limit)) return vx_error("Invalid search setup operation");
    NSString *role = setup ? @"SETUP_KEY" : search ? @"SEARCH_KEY" : @"WRITE_KEY";
    NSString *key = env[[prefix stringByAppendingString:role]];

    NSString *ca = env[[prefix stringByAppendingString:@"CA"]];
    NSString *scope = env[[prefix stringByAppendingString:@"INDEX_PREFIX"]] ?: @"";
    NSString *origin = env[[prefix stringByAppendingString:@"ENDPOINT"]];
    NSString *app = env[@"VELA_ALGOLIA_APP_ID"], *problem = nil;
    for (NSString *other in @[@"SEARCH_KEY", @"WRITE_KEY", @"SETUP_KEY"]) {
        if (![role isEqual:other] && [key isEqual:env[[prefix stringByAppendingString:other]]])
            return vx_error([NSString stringWithFormat:@"Invalid %@%@", prefix, role].UTF8String);
    }
    if (!VWMatch(key, @"[!-~]{1,4096}")) problem = role;
    else if (ca.length && !ca.isAbsolutePath) problem = @"CA";
    else if (scope.length && !VWMatch(scope, @"[A-Za-z0-9_-]{1,64}")) problem = @"INDEX_PREFIX";
    else if (algolia && !VWMatch(app, @"[A-Za-z0-9]{1,32}")) problem = @"APP_ID";
    else {
        if (algolia && !origin)
            origin = [NSString stringWithFormat:@"https://%@%@.algolia.net", app.lowercaseString, search ? @"-dsn" : @""];
        if (turbo && !origin) {
            NSString *region = env[@"VELA_TURBOPUFFER_REGION"];
            if (!VWMatch(region, @"[a-z][a-z0-9-]{1,61}[a-z0-9]")) return vx_error("Invalid VELA_TURBOPUFFER_REGION");
            origin = [NSString stringWithFormat:@"https://%@.turbopuffer.com", region];
        }
        if (!VWSearchOrigin(origin, NO)) problem = @"ENDPOINT";
    }
    if (problem) return vx_error([NSString stringWithFormat:@"Invalid %@%@", prefix, problem].UTF8String);
    if (!VWSearchName(index) || scope.length + index.length > 128) return vx_error("Invalid search index");
    NSDictionary *options = query ? typedInput(value, algolia, turbo, offset, limit) : nil;
    if (query && !options) return vx_error("Invalid hosted search options");
    if (algolia && [options[@"sort"] count]) {
        index = algoliaReplica(env[@"VELA_ALGOLIA_REPLICAS"], index, options[@"sort"]);
        if (!index || scope.length + index.length > 128)
            return vx_error("Missing or invalid VELA_ALGOLIA_REPLICAS mapping");
    }
    NSString *target = [scope stringByAppendingString:index];
    NSString *base = [origin stringByAppendingFormat:@"%@%@", algolia ? @"/1/indexes/" : turbo ? @"/v2/namespaces/" : @"/collections/", target];
    NSString *url, *method = @"POST", *type = @"application/json";
    NSData *body = nil;
    BOOL merge = [op isEqual:@"update"];
    NSDictionary *plan = nil;
    if (setup) {
        plan = setupRequest(value, algolia, target);
        if (!plan) return vx_error("Invalid search setup settings");
        if (algolia) {
            url = [base stringByAppendingString:@"/settings"];
            method = @"PUT";
        } else url = [origin stringByAppendingString:@"/collections"];
        body = [NSJSONSerialization dataWithJSONObject:plan options:0 error:NULL];
        if (!body) return vx_error("Invalid search setup settings");
    } else if (turbo) {
        NSString *field = env[@"VELA_TURBOPUFFER_QUERY_BY"];
        if (![op isEqual:@"delete"] && (!VWMatch(field, @"[a-zA-Z_][a-zA-Z0-9_]{0,63}") || [field isEqual:@"id"]))
            return vx_error("Invalid VELA_TURBOPUFFER_QUERY_BY");
        url = search ? [base stringByAppendingString:@"/query"] : base;
        NSDictionary *request = query ? typedQuery(options, YES, target, field, offset, limit)
                                      : namespaceRequest(op, field, value, offset, limit);
        if (!request) return vx_error("Invalid Turbopuffer request");
        body = [NSJSONSerialization dataWithJSONObject:request options:0 error:NULL];
        if (!body) return vx_error("Invalid Turbopuffer request");
    } else if (search) {
        if (!limit || limit > 100 || offset > 1000000 || (!query && VWUTF8(value).length > 4096))
            return vx_error("Invalid search query, limit or offset");
        NSDictionary *request;
        if (algolia) {
            url = [base stringByAppendingString:@"/query"];
            request = query ? algoliaQuery(options, offset, limit)
                            : @{@"query":value, @"offset":@(offset), @"length":@(limit),
                                @"attributesToHighlight":@[], @"attributesToSnippet":@[]};
            if (!request) return vx_error("Invalid Algolia query");
        } else {
            // A POST keeps query text out of URLs and their length limits.
            NSString *fields = env[@"VELA_TYPESENSE_QUERY_BY"];
            if (!VWMatch(fields, @"[A-Za-z0-9_.-]{1,64}(?:,[A-Za-z0-9_.-]{1,64}){0,15}"))
                return vx_error("Invalid VELA_TYPESENSE_QUERY_BY");
            url = [origin stringByAppendingString:@"/multi_search"];
            request = query ? typedQuery(options, NO, target, fields, offset, limit)
                            : @{@"searches":@[@{@"collection":target, @"q":value, @"query_by":fields,
                                              @"offset":@(offset), @"limit":@(limit)}]};
            if (!request) return vx_error("Invalid Typesense query");
        }
        body = [NSJSONSerialization dataWithJSONObject:request options:0 error:NULL];
    } else if (merge || [op isEqual:@"replace"]) {
        if (algolia) {
            url = [base stringByAppendingString:@"/batch"];
            body = algoliaBatch(value, merge ? @"partialUpdateObject" : @"updateObject");
        } else {
            url = [base stringByAppendingString:merge ? @"/documents/import?action=emplace"
                                                      : @"/documents/import?action=upsert"];
            body = typesenseLines(value);
            type = @"text/plain";
        }
        if (!body) return vx_error("Expected 1 to 100 documents with distinct valid IDs");
    } else if ([op isEqual:@"delete"]) {
        if (!VWSearchName(value)) return vx_error("Invalid search document ID");
        url = [base stringByAppendingFormat:@"%@%@", algolia ? @"/" : @"/documents/", value];
        method = @"DELETE";
    } else if (algolia && [op isEqual:@"task"]) {
        if (!VWMatch(value, @"(?:0|[1-9][0-9]{0,15})")) return vx_error("Invalid search task ID");
        url = [base stringByAppendingFormat:@"/task/%@", value];
        method = @"GET";
    } else return vx_error("Invalid search operation");
    if (body.length > hostedBody) return vx_error("Search body exceeds 512 KiB");
    NSArray *credentials = algolia ? @[[@"X-Algolia-Application-Id: " stringByAppendingString:app],
                                       [@"X-Algolia-API-Key: " stringByAppendingString:key]]
                                   : @[[@"X-TYPESENSE-API-KEY: " stringByAppendingString:key]];
    if (turbo) credentials = @[[@"Authorization: Bearer " stringByAppendingString:key]];
    NSArray *headers = [credentials arrayByAddingObjectsFromArray:
                        @[[@"Content-Type: " stringByAppendingString:type], @"Accept: application/json"]];
    NSMutableData *data = [NSMutableData data];
    long code = VWSearchTransfer(url, headers, ca, method, body, data);
    if (!code) return vx_error("Search transport failed or response exceeded 1 MiB");
    if (code != (setup && !algolia ? 201 : 200))
        return vx_error([NSString stringWithFormat:@"Search service returned HTTP %ld", code].UTF8String);
    if (setup) {
        if (!VWValidJSONObject(data)) return vx_error("Invalid search setup response");
        NSDictionary *reply = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
        if (reply[@"error"]) return vx_error("Invalid search setup response");
        if (!algolia) {
            if (!createdCollection(plan, reply)) return vx_error("Unexpected Typesense collection");
            return vx_ok("", 0);
        }
        if (!VWSearchInteger(reply[@"taskID"])) return vx_error("Invalid search setup task");
        NSData *task = [NSJSONSerialization dataWithJSONObject:@{@"taskID":reply[@"taskID"]} options:0 error:NULL];
        return vx_ok(task.bytes, task.length);
    }
    if (!data.length || !VWDecode(data)) return vx_error("Expected UTF-8 search response");
    return vx_ok(data.bytes, data.length);
}

vx_result vx_ext_ormSearchHosted(const char *provider, const char *op, const char *index, const char *value,
                                 uint64_t offset, uint64_t limit) {
    @autoreleasepool {
        if (vx_len(provider) != strlen(provider) || vx_len(op) != strlen(op) || vx_len(index) != strlen(index))
            return vx_error("Invalid hosted search operation");
        if (vx_len(value) > hostedBody) return vx_error("Search body exceeds 512 KiB");
        NSString *text = vx_len(value) == strlen(value) ? @(value) : nil;
        if (!text) return vx_error("Expected UTF-8 search input");
        return hosted(@(provider), @(op), @(index), text, offset, limit);
    }
}

// Unset selects the Meilisearch adapter. Unknown names fail before any request.
vx_result vx_ext_ormSearchProvider(void) {
    @autoreleasepool {
        NSString *name = NSProcessInfo.processInfo.environment[@"VELA_SEARCH_PROVIDER"] ?: @"meilisearch";
        if (![@[@"meilisearch", @"algolia", @"typesense", @"turbopuffer"] containsObject:name])
            return vx_error("Invalid VELA_SEARCH_PROVIDER");
        return vx_ok(name.UTF8String, strlen(name.UTF8String));
    }
}
