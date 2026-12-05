#include <libproc.h>
#include <netinet/in.h>
#include <stdbool.h>
#include <stdlib.h>
#include <sys/proc_info.h>
#include <sys/socket.h>

bool brindle_owns_tcp_listener(int pid, uint16_t port) {
    int capacity = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, NULL, 0);
    if (capacity <= 0) {
        return false;
    }
    struct proc_fdinfo *fds = malloc((size_t)capacity);
    if (fds == NULL) {
        return false;
    }
    int bytes = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, fds, capacity);
    bool owns_listener = false;
    for (int i = 0; i < bytes / (int)sizeof(*fds); i++) {
        if (fds[i].proc_fdtype != PROX_FDTYPE_SOCKET) {
            continue;
        }
        struct socket_fdinfo fd;
        if (proc_pidfdinfo(pid, fds[i].proc_fd, PROC_PIDFDSOCKETINFO, &fd, sizeof(fd)) != (int)sizeof(fd)) {
            continue;
        }
        const struct socket_info *socket = &fd.psi;
        if (socket->soi_family != AF_INET || socket->soi_kind != SOCKINFO_TCP ||
            (socket->soi_options & SO_REUSEPORT) != 0) {
            continue;
        }
        const struct tcp_sockinfo *tcp = &socket->soi_proto.pri_tcp;
        if (tcp->tcpsi_state == TSI_S_LISTEN && tcp->tcpsi_ini.insi_lport == htons(port) &&
            tcp->tcpsi_ini.insi_laddr.ina_46.i46a_addr4.s_addr == htonl(INADDR_LOOPBACK)) {
            owns_listener = true;
            break;
        }
    }
    free(fds);
    return owns_listener;
}
