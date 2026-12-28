#import "auth_store.h"

// Keep only one plaintext seed in scope while scanning each primary key index.
// Both tables share one transaction, including any interrupted enrollments.
static BOOL migrateSeeds(VAStore *db, BOOL pending, BOOL apply, NSUInteger *count, NSUInteger *changed) {
    NSString *source = pending ?
        @"SELECT e.session,s.user_id,e.wrapped FROM auth_enrollments e "
         "LEFT JOIN auth_sessions s ON s.token_hash=e.session" :
        @"SELECT f.user_id,f.user_id,f.wrapped FROM auth_factors f";
    NSString *index = pending ? @"e.session" : @"f.user_id";
    NSString *first = [NSString stringWithFormat:@"%@ ORDER BY %@ LIMIT 1", source, index];
    NSString *next = [NSString stringWithFormat:@"%@ WHERE %@>? ORDER BY %@ LIMIT 1", source, index, index];
    const char *update = pending ?
        "UPDATE auth_enrollments SET wrapped=? WHERE session=? AND wrapped=?" :
        "UPDATE auth_factors SET wrapped=? WHERE user_id=? AND wrapped=?";
    id cursor = nil;
    for (;;) {
        @autoreleasepool {
            NSArray *row = VAQuery(db, cursor ? next.UTF8String : first.UTF8String, cursor ? @[cursor] : @[]);
            if (!row) return NO;
            if (!row.count) return YES;
            cursor = row[0];
            if (![row[1] isKindOfClass:NSNumber.class] || ![row[2] isKindOfClass:NSData.class]) return NO;
            NSData *seed = VAUnwrapSeed(row[1], row[2]);
            if (!seed) return NO;
            NSData *wrapped = VAWrapSeed(row[1], seed);
            if (!wrapped) return NO;
            ++*count;
            if ([wrapped isEqual:row[2]]) continue;
            if (apply && (!VAQuery(db, update, @[wrapped, cursor, row[2]]) || db->changes != 1)) return NO;
            ++*changed;
        }
    }
}

int VARewrapCommand(int argc, char **argv) {
    if (argc != 4 || (strcmp(argv[3], "--plan") && strcmp(argv[3], "--apply"))) {
        fputs("usage: app --auth-rewrap DATABASE --plan|--apply\n", stderr);
        return 2;
    }
    if (!VAKeys(@"vela-web/totp/v1/0").count) {
        fputs("Expected a valid application key and previous keys.\n", stderr);
        return 1;
    }
    BOOL apply = !strcmp(argv[3], "--apply");
    NSString *report = VAStoreTransaction(@(argv[2]), ^id(VAStore *db) {
        // SQLite already has a writer lock. Prevent PostgreSQL inserts and
        // replacements from crossing the cursor during this maintenance run.
        if (db->postgres && !VAQuery(db, "LOCK TABLE auth_factors,auth_enrollments IN SHARE ROW EXCLUSIVE MODE", @[]))
            return nil;
        NSUInteger confirmed = 0, pending = 0, changed = 0;
        if (!migrateSeeds(db, NO, apply, &confirmed, &changed) ||
            !migrateSeeds(db, YES, apply, &pending, &changed)) return nil;
        return VAJSON(@{@"store":db->postgres ? @"postgresql" : @"sqlite",
                        @"mode":apply ? @"apply" : @"plan", @"confirmed":@(confirmed),
                        @"pending":@(pending), @"needs_rewrap":@(changed), @"updated":@(apply ? changed : 0)});
    });
    if (!report) {
        fputs("Could not verify or migrate every authenticator seed. Check the store and key files.\n", stderr);
        return 1;
    }
    puts(report.UTF8String);
    return 0;
}
