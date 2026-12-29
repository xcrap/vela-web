#ifndef VELA_WEB_CHANNEL_H
#define VELA_WEB_CHANNEL_H
#include "../native/server.h"
#include <sys/types.h>

// Only the two endpoints of a private socket ever exchange these frames.
// Allow for form escaping and metadata, separately from the 16 MiB HTTP cap.
enum { CALL_FD = 3, WATCH_FD = 4, CALL_LIMIT = 128 * 1024, REPLY_LIMIT = 16777216 + 1024 };

bool web_spawn(pid_t *pid, int channel, int guard, const char *database, unsigned workers);
bool web_send_call(int fd, int call, int64_t deadline);
bool web_submit_call(int fd, int call, int64_t deadline);
int web_receive_call(int fd, int64_t *deadline);
bool web_broker_draining(int fd);
bool web_notify(int fd);
bool web_ack(int fd);
bool web_no_sigpipe(int fd);
bool web_write_frame(int fd, const char *data, size_t length, int64_t deadline);
vx_result web_read_frame(int fd, size_t limit, int64_t deadline);

#endif
