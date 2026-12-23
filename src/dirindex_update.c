/*
 * Copyright (C) 2026 Lenik <dirindex@bodz.net>
 * SPDX-License-Identifier: AGPL-3.0-or-later
 *
 * Setuid-root capable launcher for `dirindex-update`.
 *
 * On Linux, setuid bits are ignored on #! scripts. This small C binary
 * sanitizes the environment, enforces setuid privilege boundaries, and
 * execs Python in isolated mode (`python3 -I`) against the fixed installed
 * `dirindex-update.py` entry script.
 *
 * Security model when installed setuid root (geteuid() == 0 && getuid() != 0):
 *   - If the caller requests a custom database (-f / --db-file / -o / --output),
 *     custom root directory (-d / --root-dir), or custom config (-c / --config),
 *     privileges are irreversibly dropped back to the real uid/gid before
 *     exec so a non-root user cannot write arbitrary files as root.
 *   - Otherwise, root privileges are kept ONLY to update the fixed system
 *     database (/var/log/dirindex/dirindex.db) via `--system-db`, with
 *     dangerous environment variables stripped and `python3 -I` enforced.
 */

#define _GNU_SOURCE

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <io.h>
#include <process.h>
#ifndef R_OK
#define R_OK 4
#endif
#else
#include <unistd.h>
#endif

#ifndef DIRINDEX_PYTHON_BIN
#define DIRINDEX_PYTHON_BIN "/usr/bin/python3"
#endif

#ifndef DIRINDEX_UPDATE_ENTRY
#define DIRINDEX_UPDATE_ENTRY "/usr/share/dirindex/dirindex-update.py"
#endif

#ifndef _WIN32
static int has_custom_db_or_conf_arg(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (strcmp(a, "--") == 0) {
            break;
        }
        if (strcmp(a, "-f") == 0 || strcmp(a, "--db-file") == 0 ||
            strcmp(a, "-d") == 0 || strcmp(a, "--root-dir") == 0 ||
            strcmp(a, "-o") == 0 || strcmp(a, "--output") == 0 ||
            strcmp(a, "-c") == 0 || strcmp(a, "--config") == 0) {
            return 1;
        }
        if (strncmp(a, "--db-file=", 10) == 0 || strncmp(a, "--root-dir=", 11) == 0 ||
            strncmp(a, "--output=", 9) == 0 || strncmp(a, "--config=", 9) == 0) {
            return 1;
        }
        if (a[0] == '-' && (a[1] == 'f' || a[1] == 'd' || a[1] == 'o' || a[1] == 'c') && a[2] != '\0') {
            return 1;
        }
    }
    return 0;
}

static void sanitize_env_for_setuid(void) {
    static const char *const drop_vars[] = {
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONINSPECT",
        "PYTHONWARNINGS",
        "PYTHONOPTIMIZE",
        "PYTHONDEBUG",
        "PYTHONVERBOSE",
        "PYTHONCOERCECLOCALE",
        "PYTHONUTF8",
        "DIRINDEX_DB",
        "DIRINDEX_CONF",
        "DIRINDEX_LOCALEDIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "LD_DEBUG",
        "GCONV_PATH",
        "GETCONF_DIR",
        "HOSTALIASES",
        "LOCALDOMAIN",
        "MALLOC_TRACE",
        "NLSPATH",
        "RESOLV_HOST_CONF",
        "RES_OPTIONS",
        "TMPDIR",
        "ENV",
        "BASH_ENV",
        "IFS",
        NULL
    };

    for (size_t i = 0; drop_vars[i] != NULL; i++) {
        unsetenv(drop_vars[i]);
    }
    setenv("PATH", "/usr/sbin:/usr/bin:/sbin:/bin", 1);
}
#endif

int main(int argc, char **argv) {
    int is_setuid = 0;
    int use_system_db = 0;

#ifndef _WIN32
    uid_t ruid = getuid();
    uid_t euid = geteuid();
    gid_t rgid = getgid();
    gid_t egid = getegid();
    is_setuid = (ruid != euid) || (rgid != egid);

    if (is_setuid) {
        sanitize_env_for_setuid();
        if (has_custom_db_or_conf_arg(argc, argv)) {
            /* Drop elevated privileges irreversibly for user-specified DB paths. */
            if (setgid(rgid) != 0 || setuid(ruid) != 0) {
                fprintf(stderr, "dirindex-update: failed to drop privileges: %s\n", strerror(errno));
                return 1;
            }
            if (geteuid() != ruid || getegid() != rgid) {
                fprintf(stderr, "dirindex-update: privilege drop verification failed\n");
                return 1;
            }
        } else if (euid == 0) {
            use_system_db = 1;
        }
    }
#endif

    const char *script = DIRINDEX_UPDATE_ENTRY;
#ifdef DIRINDEX_DEV_ENTRY
    if (!is_setuid && access(DIRINDEX_DEV_ENTRY, R_OK) == 0) {
        int prefer_dev = (access(script, R_OK) != 0);
#ifndef _WIN32
        if (!prefer_dev) {
            char exe_path[4096];
            ssize_t len = readlink("/proc/self/exe", exe_path, sizeof(exe_path) - 1);
            if (len > 0) {
                exe_path[len] = '\0';
                char *slash = strrchr(exe_path, '/');
                if (slash != NULL) {
                    size_t dir_len = (size_t)(slash - exe_path);
                    if (strncmp(DIRINDEX_DEV_ENTRY, exe_path, dir_len) == 0 &&
                        DIRINDEX_DEV_ENTRY[dir_len] == '/') {
                        prefer_dev = 1;
                    }
                }
            }
        }
#endif
        if (prefer_dev) {
            script = DIRINDEX_DEV_ENTRY;
        }
    }
#endif

    if (access(script, R_OK) != 0) {
        fprintf(stderr, "dirindex-update: cannot access %s: %s\n", script, strerror(errno));
        return 1;
    }

    /* Build argv: [python3, "-I", script, (--system-db?), user_args..., NULL] */
    size_t extra = use_system_db ? 4 : 3;
    char **new_argv = calloc((size_t)argc + extra + 1, sizeof(char *));
    if (!new_argv) {
        fprintf(stderr, "dirindex-update: out of memory\n");
        return 1;
    }

    size_t k = 0;
#ifdef _WIN32
    new_argv[k++] = (char *)"python3";
#else
    new_argv[k++] = (char *)DIRINDEX_PYTHON_BIN;
#endif
    new_argv[k++] = (char *)"-I";
    new_argv[k++] = (char *)script;
    if (use_system_db) {
        new_argv[k++] = (char *)"--system-db";
    }

    for (int i = 1; i < argc; i++) {
        /* Never allow unprivileged caller to inject --system-db manually. */
        if (is_setuid && strcmp(argv[i], "--system-db") == 0) {
            continue;
        }
        new_argv[k++] = argv[i];
    }
    new_argv[k] = NULL;

#ifdef _WIN32
    intptr_t rc = _spawnvp(_P_WAIT, "python3", (const char *const *)new_argv);
    if (rc == -1) {
        new_argv[0] = (char *)"python";
        rc = _spawnvp(_P_WAIT, "python", (const char *const *)new_argv);
    }
    if (rc == -1) {
        fprintf(stderr, "dirindex-update: spawn python failed: %s\n", strerror(errno));
        free(new_argv);
        return 127;
    }
    free(new_argv);
    return (int)rc;
#else
    execv(DIRINDEX_PYTHON_BIN, new_argv);
    fprintf(stderr, "dirindex-update: exec %s failed: %s\n", DIRINDEX_PYTHON_BIN, strerror(errno));
    free(new_argv);
    return 127;
#endif
}
