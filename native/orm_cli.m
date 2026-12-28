#import "orm.h"
#include <stdio.h>
#include <stdlib.h>

// Private stdio bridge for one dbtools invocation. The host command reads
// trusted migration files, not SQL from HTTP requests. All commands in one
// invocation share a real connection, including advisory locks and savepoints.
static id dispatchPlan(VWConnection *connection, NSDictionary *plan, NSString **error) {
    if (![plan isKindOfClass:NSDictionary.class]) return vwDatabaseError(error, @"Invalid database request");
    NSString *control = plan[@"transaction"];
    if (control) {
        if (![@[@"begin", @"commit", @"rollback"] containsObject:control])
            return vwDatabaseError(error, @"Invalid transaction operation");
        return [connection transaction:control error:error] ? @0 : nil;
    }
    NSString *sql = plan[@"sql"];
    NSArray *bindings = plan[@"args"];
    if (![sql isKindOfClass:NSString.class] || ![bindings isKindOfClass:NSArray.class] ||
        strlen(sql.UTF8String) != [sql lengthOfBytesUsingEncoding:NSUTF8StringEncoding])
        return vwDatabaseError(error, @"Invalid database command");
    for (id value in bindings) {
        if (value != NSNull.null && (![value isKindOfClass:NSString.class] ||
             strlen([value UTF8String]) != [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding]))
            return vwDatabaseError(error, @"Expected NUL-free text binding");
    }
    return [connection query:sql values:bindings read:[plan[@"read"] boolValue] error:error];
}

vx_result vx_ext_ormConsole(const char *database) {
    NSString *problem;
    VWConnection *connection = vwConnect(@(database), &problem);
    if (!connection) return vx_error(problem.UTF8String);
    char *line = NULL;
    size_t capacity = 0;
    ssize_t n;
    while ((n = getline(&line, &capacity, stdin)) > 0) {
        @autoreleasepool {
            NSData *input = [NSData dataWithBytesNoCopy:line length:n freeWhenDone:NO];
            NSDictionary *plan = [NSJSONSerialization JSONObjectWithData:input options:0 error:NULL];
            NSString *error;
            id value = dispatchPlan(connection, plan, &error);
            NSDictionary *result = value ? @{@"value":value} : @{@"error":error ?: @"Database operation failed"};
            NSData *output = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
            if (!output || fwrite(output.bytes, 1, output.length, stdout) != output.length ||
                fputc('\n', stdout) == EOF || fflush(stdout)) {
                problem = @"Database response could not be written";
                break;
            }
        }
    }
    free(line);
    VWDatabaseReset();
    return problem ? vx_error(problem.UTF8String) : vx_ok("", 0);
}
