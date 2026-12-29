#ifndef SD_VOLUME_CONTROL_H
#define SD_VOLUME_CONTROL_H
#include <sys/types.h>
#include <stdint.h>

// Called only from a dedicated helper, in the private store directory.
int sd_owner_lock(void);
int sd_prepare_shutdown(void);
// 0 for clean, 1 if verification is required, -1 for an invalid marker.
int sd_recovery_state(void);
int sd_mark_active(void);
int sd_mark_clean(void);
int sd_listener(void);
// -2 requests a graceful eject after SIGTERM, SIGQUIT or SIGINT.
int sd_accept_command(int listener, char *request);
int sd_control_call(char request);
void sd_finish_listening(int listener);
int sd_launch(const char *executable, const char *path);
// Inherit the volume pin and standard streams. Return the
// command exit status, or -1 and errno if spawning or waiting failed.
int sd_run_cargo(char **arguments);
int sd_mount_kind(const char *path);
int sd_flush_volume(const char *path);
int sd_exclusive_rename(const char *from, const char *to);
#endif
