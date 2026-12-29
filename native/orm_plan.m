#import "orm_relations.h"

@implementation VWRelation
@end

static BOOL valid(id value) {
    return vwIdentifier(value, NO) != nil;
}

static BOOL textKey(id value) {
    return [value isKindOfClass:NSString.class] && [value length] &&
           [value length] <= 128 && strlen([value UTF8String]) == [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
}

static NSArray *columns(id text) {
    if (![text isKindOfClass:NSString.class]) return nil;
    NSMutableArray *result = [NSMutableArray array];
    NSMutableSet *seen = [NSMutableSet set];
    for (NSString *item in [text componentsSeparatedByString:@","]) {
        NSString *field = [item stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (!valid(field) || [field.lowercaseString hasPrefix:@"__vw_"] ||
            [seen containsObject:field.lowercaseString] || result.count >= 64) return nil;
        [result addObject:field];
        [seen addObject:field.lowercaseString];
    }
    return result;
}

static BOOL base(VWRelation *plan, NSArray *spec) {
    if (![spec isKindOfClass:NSArray.class] || spec.count < 3 || !valid(spec[1]) || !valid(spec[2])) return NO;
    NSString *kind = spec[0];
    plan.model = spec[1];
    plan.source = @"id";
    plan.target = spec[2];
    if (spec.count == 3 && [@[@"children", @"one", @"latest", @"owner"] containsObject:kind]) {
        if ([kind isEqual:@"owner"]) {
            plan.source = spec[2];
            plan.target = @"id";
        }
        plan.single = ![kind isEqual:@"children"];
        plan.latest = [kind isEqual:@"latest"];
        return YES;
    }
    if (spec.count == 4 && [kind isEqual:@"morph"] && [spec[3] isKindOfClass:NSString.class]) {
        NSDictionary *types = vwParse(spec[3]);
        if (![types isKindOfClass:NSDictionary.class] || !types.count || types.count > 16) return NO;
        for (NSString *alias in types) if (!textKey(alias) || !valid(types[alias])) return NO;
        plan.models = types;
        plan.discriminator = spec[1];
        plan.source = spec[2];
        plan.target = @"id";
        plan.single = YES;
        return YES;
    }
    BOOL morph = [kind isEqual:@"morphPivot"];
    if (spec.count != (morph ? 7 : 5) || !valid(spec[3]) || !valid(spec[4])) return NO;
    if (!morph && ![@[@"pivot", @"through", @"oneThrough"] containsObject:kind]) return NO;
    if (morph && (!valid(spec[5]) || !textKey(spec[6]) ||
        [spec[5] caseInsensitiveCompare:spec[3]] == NSOrderedSame ||
        [spec[5] caseInsensitiveCompare:spec[4]] == NSOrderedSame)) return NO;
    plan.pivot = morph || [kind isEqual:@"pivot"];
    if (plan.pivot && [spec[3] caseInsensitiveCompare:spec[4]] == NSOrderedSame) return NO;
    plan.single = [kind isEqual:@"oneThrough"];
    plan.intermediate = spec[2];
    plan.ownerKey = spec[3];
    plan.joinKey = spec[4];
    plan.target = @"__vw_owner";
    return YES;
}

static VWRelation *parse(NSString *name, NSArray *spec, unsigned depth, unsigned *branches) {
    if (!valid(name) || depth > 5 || ++*branches > 16) return nil;
    VWRelation *plan = [VWRelation new];
    plan.name = name;
    NSMutableArray *children = [NSMutableArray array], *filters = [NSMutableArray array];
    NSMutableSet *names = [NSMutableSet set];
    BOOL pivotFilter = NO, ofMany = NO;
    while ([spec isKindOfClass:NSArray.class] && spec.count) {
        NSString *kind = spec[0];
        if ([kind isEqual:@"nested"] && spec.count == 4) {
            VWRelation *child = parse(spec[2], spec[3], depth + 1, branches);
            if (!child || [names containsObject:child.name]) return nil;
            [names addObject:child.name];
            [children addObject:child];
        } else if (([kind isEqual:@"where"] || [kind isEqual:@"wherePivot"]) && spec.count == 4) {
            if (filters.count >= 8 || !valid(spec[2]) || ![spec[3] isKindOfClass:NSString.class]) return nil;
            BOOL pivot = [kind isEqual:@"wherePivot"];
            pivotFilter |= pivot;
            [filters addObject:@[spec[2], @"=", spec[3], @(pivot)]];
        } else if ([kind isEqual:@"compare"] && spec.count == 5) {
            if (filters.count >= 8 || !valid(spec[2]) || ![spec[4] isKindOfClass:NSString.class] ||
                ![@[@"=", @"<>", @"<", @"<=", @">", @">=", @"LIKE", @"NOT LIKE"] containsObject:spec[3]]) return nil;
            [filters addObject:@[spec[2], spec[3], spec[4], @0]];
        } else if ([kind isEqual:@"take"] && spec.count == 3 && !plan.take) {
            if (![spec[2] isKindOfClass:NSString.class] || [spec[2] length] > 4) return nil;
            plan.take = [spec[2] integerValue];
            if (!plan.take || plan.take > 1000 || ![@(plan.take).stringValue isEqual:spec[2]]) return nil;
        } else if (spec.count == 4 && !plan.order && [@[@"order", @"pivotOrder", @"ofMany"] containsObject:kind]) {
            if (!valid(spec[2]) || ![@[@"ASC", @"DESC"] containsObject:spec[3]]) return nil;
            plan.order = spec[2];
            plan.direction = spec[3];
            plan.pivotOrder = [kind isEqual:@"pivotOrder"];
            ofMany = [kind isEqual:@"ofMany"];
        } else if (spec.count == 2 && !plan.aggregate && [@[@"count", @"exists"] containsObject:kind]) {
            plan.aggregate = kind;
        } else if (spec.count == 3 && !plan.aggregate &&
                   [@[@"sum", @"avg", @"min", @"max"] containsObject:kind] && valid(spec[2])) {
            plan.aggregate = kind;
            plan.measure = spec[2];
        } else if ([kind isEqual:@"columns"] && spec.count == 3 && !plan.columns) {
            plan.columns = columns(spec[2]);
            if (!plan.columns) return nil;
        } else if ([kind isEqual:@"pivotColumns"] && spec.count == 3 && !plan.pivotColumns) {
            plan.pivotColumns = columns(spec[2]);
            if (!plan.pivotColumns) return nil;
        } else break;
        spec = spec[1];
    }
    if (!base(plan, spec) || (plan.aggregate && (children.count || plan.columns || plan.pivotColumns ||
        (plan.single && ![plan.aggregate isEqual:@"exists"])))) return nil;
    if ((plan.take || plan.order) && (plan.aggregate || plan.single)) return nil;
    if ((pivotFilter || plan.pivotColumns || plan.pivotOrder) && !plan.pivot) return nil;
    if ([spec[0] isEqual:@"morphPivot"]) [filters addObject:@[spec[5], @"=", spec[6], @1]];
    if (plan.pivotColumns && ([names containsObject:@"pivot"] || [plan.columns containsObject:@"pivot"])) return nil;
    if (ofMany) {
        if (plan.take) return nil;
        plan.single = YES;
    }
    // Owners and morph targets already use their primary key. For other
    // single relations rank in SQL so large child sets fit the graph budget.
    if (plan.single && !plan.aggregate && !plan.models && ![spec[0] isEqual:@"owner"]) plan.take = 1;
    if (plan.columns) {
        for (VWRelation *child in children) {
            if (![plan.columns containsObject:child.source] ||
                (child.discriminator && ![plan.columns containsObject:child.discriminator])) return nil;
        }
    }
    plan.filters = filters.reverseObjectEnumerator.allObjects;
    plan.children = children.reverseObjectEnumerator.allObjects;
    return plan;
}

VWRelation *vwPlanRelation(NSString *name, NSArray *definition) {
    unsigned branches = 0;
    return parse(name, definition, 1, &branches);
}

// Link mutations require a plain pivot. Read-only filters and nested
// descriptors must never silently disappear during a write.
NSArray *vwPivot(NSString *definition) {
    NSArray *spec = vwParse(definition);
    if (![spec isKindOfClass:NSArray.class] || !spec.count ||
        ![@[@"pivot", @"morphPivot"] containsObject:spec.firstObject]) return nil;
    return vwPlanRelation(@"links", spec) ? spec : nil;
}
