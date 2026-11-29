/*
 * setuid-root launcher for student Python.
 *
 * The API process is uid 10001 and cannot chroot or change uid. This binary
 * is mode 4750 root:codelens, so only the API user can run it. It copies the
 * boot script and the student file into a jail that contains the Python
 * runtime and nothing else (no /proc, no application tree), chroots, drops
 * to uid 10002, and execs the interpreter. The boot script then applies
 * rlimits and a seccomp filter.
 *
 * Docker's default capability set includes CAP_SETUID, CAP_SETGID, and
 * CAP_SYS_CHROOT. CAP_SYS_ADMIN is not required, and the container must not
 * be started with no-new-privileges (that would ignore the setuid bit).
 *
 * Build: gcc -O2 -Wall -Wextra -o codelens-sandbox codelens-sandbox.c
 */

#define _GNU_SOURCE

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <ftw.h>
#include <grp.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#define JAIL "/opt/codelens-jail"
#define SANDBOX_UID 10002
#define SANDBOX_GID 10002
#define MAX_COPY (256 * 1024)

static volatile sig_atomic_t stop_requested = 0;

static void on_stop(int sig) {
    (void)sig;
    stop_requested = 1;
}

static void die(const char *msg) {
    fprintf(stderr, "sandbox: %s: %s\n", msg, strerror(errno));
    _exit(1);
}

static void remove_job(const char *job);

static void die_job(const char *job, const char *msg) {
    remove_job(job);
    die(msg);
}

static long parse_bound(const char *text, long lo, long hi, const char *name) {
    char *end = NULL;
    long value;

    errno = 0;
    value = strtol(text, &end, 10);
    if (errno != 0 || end == text || *end != '\0' || value < lo || value > hi) {
        fprintf(stderr, "sandbox: bad %s\n", name);
        _exit(1);
    }
    return value;
}

static int copy_fd(int in_fd, const char *dest) {
    char buf[8192];
    int out;
    ssize_t n;
    size_t total = 0;

    if (lseek(in_fd, 0, SEEK_SET) < 0) {
        return -1;
    }
    out = open(dest, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0644);
    if (out < 0) {
        return -1;
    }
    while ((n = read(in_fd, buf, sizeof buf)) > 0) {
        ssize_t off = 0;
        total += (size_t)n;
        if (total > MAX_COPY) {
            close(out);
            errno = EFBIG;
            return -1;
        }
        while (off < n) {
            ssize_t wrote = write(out, buf + off, (size_t)(n - off));
            if (wrote < 0) {
                close(out);
                return -1;
            }
            off += wrote;
        }
    }
    if (n < 0 || fchmod(out, 0644) != 0) {
        close(out);
        return -1;
    }
    close(out);
    return 0;
}

static int open_regular(const char *path) {
    int fd;
    struct stat st;

    fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0 || st.st_size > MAX_COPY) {
        close(fd);
        errno = EINVAL;
        return -1;
    }
    return fd;
}

static int rm_cb(const char *fpath, const struct stat *sb, int typeflag, struct FTW *ftwbuf) {
    (void)sb;
    (void)ftwbuf;
    if (typeflag == FTW_DP || typeflag == FTW_D) {
        rmdir(fpath);
    } else {
        unlink(fpath);
    }
    return 0;
}

static void remove_job(const char *job) {
    const char prefix[] = JAIL "/work/job";
    if (strncmp(job, prefix, sizeof prefix - 1) != 0 || strstr(job, "..") != NULL) {
        return;
    }
    nftw(job, rm_cb, 8, FTW_DEPTH | FTW_PHYS | FTW_MOUNT);
}

static void sweep_group(pid_t group) {
    DIR *dir;
    struct dirent *ent;
    pid_t self = getpid();

    dir = opendir("/proc");
    if (dir == NULL) {
        return;
    }
    while ((ent = readdir(dir)) != NULL) {
        char *end = NULL;
        long pid = strtol(ent->d_name, &end, 10);
        if (end == ent->d_name || *end != '\0' || pid <= 0 || pid == self) {
            continue;
        }
        if (getpgid((pid_t)pid) == group) {
            kill((pid_t)pid, SIGKILL);
        }
    }
    closedir(dir);
}

static int read_python(char *buf, size_t buflen) {
    int fd;
    ssize_t n;
    char *nl;

    fd = open(JAIL "/python-path", O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    n = read(fd, buf, buflen - 1);
    close(fd);
    if (n <= 0) {
        errno = EINVAL;
        return -1;
    }
    buf[n] = '\0';
    nl = strchr(buf, '\n');
    if (nl != NULL) {
        *nl = '\0';
    }
    if (buf[0] != '/' || strstr(buf, "..") != NULL || strlen(buf) < 2) {
        errno = EINVAL;
        return -1;
    }
    return 0;
}

static void close_from(int first) {
    int fd;
    for (fd = first; fd < 1024; fd++) {
        close(fd);
    }
}

static void become_student(long cpu, long mem, long nproc, const char *inside, const char *python) {
    struct rlimit lim;
    char cpu_s[32], mem_s[32], nproc_s[32];
    char boot[PATH_MAX];
    char main_path[PATH_MAX];
    char scratch[PATH_MAX];
    char home[64 + PATH_MAX];
    char tmp[64 + PATH_MAX];
    char *argv[9];
    char *envp[9];
    int boot_len;
    int main_len;

    boot_len = snprintf(boot, sizeof boot, "%s/boot.py", inside);
    main_len = snprintf(main_path, sizeof main_path, "%s/main.py", inside);
    if (boot_len < 0 || main_len < 0 || (size_t)boot_len >= sizeof boot || (size_t)main_len >= sizeof main_path) {
        errno = ENAMETOOLONG;
        die("path");
    }
    if (snprintf(scratch, sizeof scratch, "%s/scratch", inside) >= (int)sizeof scratch) {
        errno = ENAMETOOLONG;
        die("path");
    }
    if (chroot(JAIL) != 0) {
        die("chroot");
    }
    if (chdir(inside) != 0 || chdir("scratch") != 0) {
        die("chdir");
    }

    close_from(3);

    lim.rlim_cur = lim.rlim_max = (rlim_t)cpu;
    if (setrlimit(RLIMIT_CPU, &lim) != 0) {
        die("cpu limit");
    }
    lim.rlim_cur = lim.rlim_max = (rlim_t)mem;
    if (setrlimit(RLIMIT_AS, &lim) != 0) {
        die("memory limit");
    }
    lim.rlim_cur = lim.rlim_max = 1000000;
    if (setrlimit(RLIMIT_FSIZE, &lim) != 0) {
        die("file limit");
    }
    lim.rlim_cur = lim.rlim_max = (rlim_t)nproc;
    if (setrlimit(RLIMIT_NPROC, &lim) != 0) {
        die("process limit");
    }
    lim.rlim_cur = lim.rlim_max = 128;
    if (setrlimit(RLIMIT_NOFILE, &lim) != 0) {
        die("fd limit");
    }
    lim.rlim_cur = lim.rlim_max = 0;
    if (setrlimit(RLIMIT_CORE, &lim) != 0) {
        die("core limit");
    }

    if (setgroups(0, NULL) != 0) {
        die("setgroups");
    }
    if (setresgid(SANDBOX_GID, SANDBOX_GID, SANDBOX_GID) != 0) {
        die("setgid");
    }
    if (setresuid(SANDBOX_UID, SANDBOX_UID, SANDBOX_UID) != 0) {
        die("setuid");
    }
    if (geteuid() != SANDBOX_UID || getuid() != SANDBOX_UID) {
        errno = EPERM;
        die("uid");
    }
    if (prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0) {
        die("dumpable");
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        die("no_new_privs");
    }
    if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0) != 0) {
        die("pdeathsig");
    }

    snprintf(cpu_s, sizeof cpu_s, "%ld", cpu);
    snprintf(mem_s, sizeof mem_s, "%ld", mem);
    snprintf(nproc_s, sizeof nproc_s, "%ld", nproc);
    snprintf(home, sizeof home, "HOME=%s/scratch", inside);
    snprintf(tmp, sizeof tmp, "TMPDIR=%s/scratch", inside);
    argv[0] = (char *)python;
    argv[1] = "-I";
    argv[2] = "-B";
    argv[3] = boot;
    argv[4] = cpu_s;
    argv[5] = mem_s;
    argv[6] = nproc_s;
    argv[7] = main_path;
    argv[8] = NULL;
    envp[0] = "PATH=/usr/bin:/bin";
    envp[1] = "LANG=C.UTF-8";
    envp[2] = "LC_ALL=C.UTF-8";
    envp[3] = "PYTHONIOENCODING=utf-8";
    envp[4] = "PYTHONDONTWRITEBYTECODE=1";
    envp[5] = "PYTHONUNBUFFERED=1";
    envp[6] = home;
    envp[7] = tmp;
    envp[8] = NULL;
    execve(python, argv, envp);
    die("exec");
}

int main(int argc, char **argv) {
    long cpu, mem, nproc;
    int boot_fd, main_fd;
    char job[] = JAIL "/work/jobXXXXXX";
    char boot_dest[PATH_MAX];
    char main_dest[PATH_MAX];
    char scratch[PATH_MAX];
    char python[PATH_MAX];
    const char *inside;
    pid_t child, group;
    int status = 1;

    if (argc != 6) {
        fprintf(stderr, "sandbox: invalid arguments\n");
        return 1;
    }
    /* Real uid is the caller. The sandbox user must not be able to re-enter. */
    if (geteuid() != 0 || getuid() == SANDBOX_UID) {
        fprintf(stderr, "sandbox: helper is not available\n");
        return 1;
    }
    cpu = parse_bound(argv[1], 1, 30, "cpu");
    mem = parse_bound(argv[2], 32L * 1024L * 1024L, 2L * 1024L * 1024L * 1024L, "memory");
    nproc = parse_bound(argv[3], 2, 64, "processes");

    boot_fd = open_regular(argv[4]);
    main_fd = open_regular(argv[5]);
    if (boot_fd < 0 || main_fd < 0) {
        die("open input");
    }
    if (mkdtemp(job) == NULL) {
        die("mkdtemp");
    }
    if (snprintf(boot_dest, sizeof boot_dest, "%s/boot.py", job) >= (int)sizeof boot_dest ||
        snprintf(main_dest, sizeof main_dest, "%s/main.py", job) >= (int)sizeof main_dest ||
        snprintf(scratch, sizeof scratch, "%s/scratch", job) >= (int)sizeof scratch) {
        errno = ENAMETOOLONG;
        die_job(job, "path");
    }
    if (copy_fd(boot_fd, boot_dest) != 0 || copy_fd(main_fd, main_dest) != 0) {
        die_job(job, "copy");
    }
    close(boot_fd);
    close(main_fd);
    if (mkdir(scratch, 0700) != 0 || chown(scratch, SANDBOX_UID, SANDBOX_GID) != 0) {
        die_job(job, "scratch");
    }
    if (chmod(job, 0711) != 0) {
        die_job(job, "chmod");
    }
    if (read_python(python, sizeof python) != 0) {
        die_job(job, "python-path");
    }
    inside = job + strlen(JAIL);
    if (inside[0] != '/') {
        errno = EINVAL;
        die_job(job, "job path");
    }

    group = getpgrp();
    {
        struct sigaction action;
        memset(&action, 0, sizeof action);
        action.sa_handler = on_stop;
        sigemptyset(&action.sa_mask);
        /* No SA_RESTART: waitpid must return EINTR so the job directory is removed. */
        action.sa_flags = 0;
        sigaction(SIGTERM, &action, NULL);
        sigaction(SIGINT, &action, NULL);
    }
    child = fork();
    if (child < 0) {
        die("fork");
    }
    if (child == 0) {
        signal(SIGTERM, SIG_DFL);
        signal(SIGINT, SIG_DFL);
        become_student(cpu, mem, nproc, inside, python);
        _exit(1);
    }
    close(STDIN_FILENO);
    close(STDOUT_FILENO);
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) {
            break;
        }
        if (stop_requested) {
            kill(child, SIGKILL);
        }
    }
    sweep_group(group);
    remove_job(job);
    if (WIFEXITED(status)) {
        _exit(WEXITSTATUS(status));
    }
    if (WIFSIGNALED(status)) {
        _exit(128 + WTERMSIG(status));
    }
    _exit(1);
}
