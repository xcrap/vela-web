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
    if (spec.count != 5 || !valid(spec[3]) || !valid(spec[4])) return NO;
    if (![@[@"pivot", @"through", @"oneThrough"] containsObject:kind]) return NO;
    plan.pivot = [kind isEqual:@"pivot"];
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
    while ([spec isKindOfClass:NSArray.class] && spec.count) {
        NSString *kind = spec[0];
        if ([kind isEqual:@"nested"] && spec.count == 4) {
            VWRelation *child = parse(spec[2], spec[3], depth + 1, branches);
            if (!child || [names containsObject:child.name]) return nil;
            [names addObject:child.name];
            [children addObject:child];
        } else if ([kind isEqual:@"where"] && spec.count == 4) {
            if (filters.count >= 8 || !valid(spec[2]) || ![spec[3] isKindOfClass:NSString.class]) return nil;
            [filters addObject:@[spec[2], spec[3]]];
        } else if (spec.count == 2 && !plan.aggregate && [@[@"count", @"exists"] containsObject:kind]) {
            plan.aggregate = kind;
        } else if (spec.count == 3 && !plan.aggregate &&
                   [@[@"sum", @"avg", @"min", @"max"] containsObject:kind] && valid(spec[2])) {
            plan.aggregate = kind;
            plan.measure = spec[2];
        } else if ([kind isEqual:@"columns"] && spec.count == 3 && !plan.columns) {
            if (![spec[2] isKindOfClass:NSString.class]) return nil;
            NSMutableArray *columns = [NSMutableArray array];
            NSMutableSet *seen = [NSMutableSet setWithObject:@"__vw_owner"];
            for (NSString *item in [spec[2] componentsSeparatedByString:@","]) {
                NSString *field = [item stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
                if (!valid(field) || [seen containsObject:field.lowercaseString] || columns.count >= 64) return nil;
                [columns addObject:field];
                [seen addObject:field.lowercaseString];
            }
            plan.columns = columns;
        } else break;
        spec = spec[1];
    }
    if (!base(plan, spec) || (plan.aggregate && (children.count || plan.columns ||
        (plan.single && ![plan.aggregate isEqual:@"exists"])))) return nil;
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
    if (![spec isKindOfClass:NSArray.class] || ![spec.firstObject isEqual:@"pivot"]) return nil;
    return vwPlanRelation(@"links", spec) ? spec : nil;
}
