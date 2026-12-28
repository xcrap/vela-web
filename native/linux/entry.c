// The compiler emits vx_linux_entry and the runtime supplies main. The web
// host owns startup, but calls the original runtime entry for ordinary CLI
// invocations and for each dispatch in a single-threaded request worker.
#define main vw_application_main
#include "core.c"
#undef main

extern int vw_server_main(int argc, char **argv);
static int application_argc;
static char **application_argv;

int main(int argc, char **argv) {
    application_argc = argc;
    application_argv = argv;
    return vw_server_main(argc, argv);
}

int VelaMain(void) {
    return vw_application_main(application_argc, application_argv);
}

// GNUstep's decoder accepts valid prefixes. Validate the entire input with
// the same UTF-8, numeric grammar and nesting limit used by Vela's json module.
int VWCompleteJSON(const char *text, size_t length, int fragments) {
    if (!length || !vx_utf8(text, length)) return 0;
    size_t i = json_space(text, 0, length);
    if (i == length || (!fragments && text[i] != '[' && text[i] != '{')) return 0;
    size_t end = json_value(text, i, length, 0, NULL);
    return end && json_space(text, end, length) == length;
}
