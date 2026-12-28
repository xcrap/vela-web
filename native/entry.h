#pragma once
#ifdef __linux__
int VelaMain(void);
#else
extern int VelaMain(void) __asm__("_main");
#endif
