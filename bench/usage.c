// The Python driver samples the worker from outside the measured process.
// Darwin exposes the live process CPU counters in Mach absolute time units.
#include <libproc.h>
#include <mach/mach_time.h>
#include <stdint.h>
#include <sys/resource.h>

uint64_t worker_cpu_ns(int pid) {
    struct rusage_info_v0 usage;
    mach_timebase_info_data_t scale;
    if (proc_pid_rusage(pid, RUSAGE_INFO_V0, (rusage_info_t *)&usage) ||
        mach_timebase_info(&scale) != KERN_SUCCESS || !scale.denom) return 0;
    uint64_t ticks = usage.ri_user_time + usage.ri_system_time;
    return (uint64_t)((__uint128_t)ticks * scale.numer / scale.denom);
}
