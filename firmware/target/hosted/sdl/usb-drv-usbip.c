/***************************************************************************
 *             __________               __   ___.
 *   Open      \______   \ ____   ____ |  | _\_ |__   _______  ___
 *   Source     |       _//  _ \_/ ___\|  |/ /| __ \ /  _ \  \/  /
 *   Jukebox    |    |   (  <_> )  \___|    < | \_\ (  <_> > <  <
 *   Firmware   |____|_  /\____/ \___  >__|_ \|___  /\____/__/\_ \
 *                     \/            \/     \/    \/            \/
 *
 * Virtual USB device controller for the simulator.
 *
 * The simulator normally has no USB stack. With SIM_VIRTUAL_USB the real
 * stack (usb.c, usb_core.c and the class drivers) is built for the
 * simulator on top of this controller, which serves the device to a host
 * over USB/IP (TCP, default 127.0.0.1:3240). A Linux host attaches with
 * "usbip attach", a test program can speak the protocol directly.
 *
 * This program is free software; you can redistribute it and/or
 * modify it under the terms of the GNU General Public License
 * as published by the Free Software Foundation; either version 2
 * of the License, or (at your option) any later version.
 *
 * This software is distributed on an "AS IS" basis, WITHOUT WARRANTY OF ANY
 * KIND, either express or implied.
 *
 ****************************************************************************/
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <errno.h>
#include <time.h>
#include <unistd.h>
#include <pthread.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>

#include "config.h"
#include "system.h"
#include "kernel.h"
#include "usb.h"
#include "usb_ch9.h"
#include "usb_core.h"
#include "usb_drv.h"

/* provided by kernel-sdl.c */
void sim_enter_irq_handler(void);
void sim_exit_irq_handler(void);

#define USBIP_VERSION      0x0111
#define OP_REQ_DEVLIST     0x8005
#define OP_REP_DEVLIST     0x0005
#define OP_REQ_IMPORT      0x8003
#define OP_REP_IMPORT      0x0003
#define USBIP_CMD_SUBMIT   1
#define USBIP_CMD_UNLINK   2
#define USBIP_RET_SUBMIT   3
#define USBIP_RET_UNLINK   4
#define USBIP_BUSID        "1-1"
#define USBIP_SPEED_HIGH   3
#define URB_ZERO_PACKET    0x0040
#define MAX_URB_LENGTH     (16 * 1024 * 1024)
#define MAX_ISO_PACKETS    1024

struct usb_drv_ep_spec usb_drv_ep_specs[USB_NUM_ENDPOINTS];
uint8_t usb_drv_ep_specs_flags = 0;

struct iso_desc {
    uint32_t offset, length, actual, status;
};

struct urb {
    struct urb *next;
    uint32_t seqnum, devid, dir_in, ep;
    uint32_t flags;
    int length;
    int start_frame;
    int npackets;
    int interval;
    uint8_t setup[8];
    uint8_t *buf;
    int done;
    struct iso_desc *iso;
    int iso_idx;
    int ctrl_stage; /* 0 = SETUP not delivered yet, 1 = waiting for the device */
};

struct dev_xfer {
    bool busy;
    uint8_t *ptr;
    int len;
    int done;
};

struct ep_state {
    int type;
    int mps;
    bool active;
    bool halted;
    struct dev_xfer x;
    struct urb *head, *tail;
    uint64_t next_iso_ns;
};

static struct ep_state eps[USB_NUM_ENDPOINTS][2];
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cond = PTHREAD_COND_INITIALIZER;
static pthread_mutex_t tx_lock = PTHREAD_MUTEX_INITIALIZER;
static int sock = -1;
static volatile bool attached;   /* a host has imported the device */
static bool enabled;             /* usb_drv_init() has run */
static bool need_reset;          /* report a bus reset before the next URB */
static bool work;                /* the pump has something to look at */
static bool ep0_stall;
static bool ctrl_abandoned;
static int iso_queued;           /* isochronous URBs waiting, for the 1 ms tick */
static uint64_t enable_ns;
static bool started;
static int debug;

#define DBG(...) do { if(debug) { fprintf(stderr, "usbip: " __VA_ARGS__); \
                                  fputc('\n', stderr); } } while(0)

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + ts.tv_nsec;
}

static uint32_t rd32(const uint8_t *p)
{
    return (uint32_t)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3];
}

static void wr32(uint8_t *p, uint32_t v)
{
    p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v;
}

static void wr16(uint8_t *p, uint16_t v)
{
    p[0] = v >> 8; p[1] = v;
}

static int readn(int fd, void *buf, size_t n)
{
    uint8_t *p = buf;
    while(n > 0) {
        ssize_t r = recv(fd, p, n, 0);
        if(r == 0)
            return -1;
        if(r < 0) {
            if(errno == EINTR)
                continue;
            return -1;
        }
        p += r;
        n -= r;
    }
    return 0;
}

static int writen(int fd, const void *buf, size_t n)
{
    const uint8_t *p = buf;
    while(n > 0) {
        ssize_t r = send(fd, p, n, MSG_NOSIGNAL);
        if(r < 0) {
            if(errno == EINTR)
                continue;
            return -1;
        }
        p += r;
        n -= r;
    }
    return 0;
}

static void kick(void)
{
    /* lock held */
    work = true;
    pthread_cond_signal(&cond);
}

static void urb_free(struct urb *u)
{
    free(u->buf);
    free(u->iso);
    free(u);
}

/* lock held */
static void urb_push(struct ep_state *e, struct urb *u)
{
    u->next = NULL;
    if(e->tail)
        e->tail->next = u;
    else
        e->head = u;
    e->tail = u;
    if(u->iso)
        iso_queued++;
}

/* lock held */
static struct urb *urb_pop(struct ep_state *e)
{
    struct urb *u = e->head;
    if(u) {
        e->head = u->next;
        if(!e->head)
            e->tail = NULL;
        if(u->iso)
            iso_queued--;
    }
    return u;
}

/* lock held */
static struct urb *urb_remove(uint32_t seqnum, bool *was_ctrl_inflight)
{
    for(int ep = 0; ep < USB_NUM_ENDPOINTS; ep++) {
        for(int dir = 0; dir < 2; dir++) {
            struct ep_state *e = &eps[ep][dir];
            struct urb *prev = NULL;
            for(struct urb *u = e->head; u; prev = u, u = u->next) {
                if(u->seqnum != seqnum)
                    continue;
                if(prev)
                    prev->next = u->next;
                else
                    e->head = u->next;
                if(e->tail == u)
                    e->tail = prev;
                if(u->iso)
                    iso_queued--;
                *was_ctrl_inflight = (ep == 0 && u->ctrl_stage == 1);
                return u;
            }
        }
    }
    return NULL;
}

/* takes ownership of u */
static void ret_submit(struct urb *u, int status, int actual)
{
    uint8_t h[48];
    memset(h, 0, sizeof(h));
    wr32(h, USBIP_RET_SUBMIT);
    wr32(h + 4, u->seqnum);
    wr32(h + 20, (uint32_t)status);
    wr32(h + 24, (uint32_t)actual);
    wr32(h + 28, (uint32_t)u->start_frame);
    wr32(h + 32, u->iso ? (uint32_t)u->npackets : 0);
    DBG("ret seq=%u ep=%u%s status=%d actual=%d", u->seqnum, u->ep,
        u->dir_in ? "in" : "out", status, actual);

    pthread_mutex_lock(&tx_lock);
    if(sock >= 0) {
        writen(sock, h, sizeof(h));
        if(u->iso) {
            /* isochronous IN data goes on the wire without the gaps */
            if(u->dir_in)
                for(int i = 0; i < u->npackets; i++)
                    if(u->iso[i].actual)
                        writen(sock, u->buf + u->iso[i].offset, u->iso[i].actual);
            for(int i = 0; i < u->npackets; i++) {
                uint8_t d[16];
                wr32(d, u->iso[i].offset);
                wr32(d + 4, u->iso[i].length);
                wr32(d + 8, u->iso[i].actual);
                wr32(d + 12, u->iso[i].status);
                writen(sock, d, sizeof(d));
            }
        }
        else if(u->dir_in && actual > 0)
            writen(sock, u->buf, actual);
    }
    pthread_mutex_unlock(&tx_lock);
    urb_free(u);
}

/* Called in "interrupt" context. Returns true if anything moved. */
static bool pump_control(void)
{
    struct usb_ctrlrequest req;
    struct ep_state *out = &eps[0][DIR_OUT], *in = &eps[0][DIR_IN];

    pthread_mutex_lock(&lock);
    struct urb *u = out->head;
    if(!u || !enabled) {
        pthread_mutex_unlock(&lock);
        return false;
    }
    int wlen = u->setup[6] | u->setup[7] << 8;
    bool dir_in = u->setup[0] & USB_DIR_IN;

    if(u->ctrl_stage == 0) {
        bool abandoned = ctrl_abandoned;
        ctrl_abandoned = false;
        ep0_stall = false;
        out->x.busy = in->x.busy = false;
        u->ctrl_stage = 1;
        memcpy(&req, u->setup, sizeof(req));
        if(usb_drv_is_set_address(&req))
            urb_pop(out);
        pthread_mutex_unlock(&lock);

        DBG("setup %02x %02x %04x %04x %04x", req.bRequestType, req.bRequest,
            req.wValue, req.wIndex, req.wLength);
        if(abandoned)
            usb_core_control_cancelled();
        if(usb_drv_is_set_address(&req)) {
            /* owned by the controller, as on hardware */
            usb_core_notify_set_address(req.wValue);
            ret_submit(u, 0, 0);
            return true;
        }
        usb_core_setup_received(&req);
        return true;
    }

    if(ep0_stall) {
        ep0_stall = false;
        out->x.busy = in->x.busy = false;
        urb_pop(out);
        pthread_mutex_unlock(&lock);
        ret_submit(u, -EPIPE, 0);
        return true;
    }

    if(!dir_in) {
        if(wlen > 0 && u->done < wlen) {
            /* data stage, host to device */
            if(out->x.busy && out->x.len > 0) {
                int n = MIN(out->x.len, MIN(wlen, u->length));
                memcpy(out->x.ptr, u->buf, n);
                u->done = wlen;
                out->x.busy = false;
                pthread_mutex_unlock(&lock);
                usb_core_transfer_complete(0, USB_DIR_OUT, 0, n);
                return true;
            }
        }
        else if(in->x.busy) {
            /* status stage, device sends a zero-length packet */
            in->x.busy = false;
            urb_pop(out);
            pthread_mutex_unlock(&lock);
            ret_submit(u, 0, wlen);
            usb_core_transfer_complete(0, USB_DIR_IN, 0, 0);
            return true;
        }
        pthread_mutex_unlock(&lock);
        return false;
    }

    if(in->x.busy) {
        /* data stage, device to host, then the status stage */
        int full = in->x.len;
        int n = MIN(full, MIN(wlen, u->length));
        memcpy(u->buf, in->x.ptr, n);
        in->x.busy = false;
        bool status = out->x.busy;
        out->x.busy = false;
        urb_pop(out);
        pthread_mutex_unlock(&lock);
        ret_submit(u, 0, n);
        usb_core_transfer_complete(0, USB_DIR_IN, 0, full);
        if(status)
            usb_core_transfer_complete(0, USB_DIR_OUT, 0, 0);
        return true;
    }
    if(out->x.busy && out->x.len == 0) {
        /* no data from the device, status stage only */
        out->x.busy = false;
        urb_pop(out);
        pthread_mutex_unlock(&lock);
        ret_submit(u, 0, 0);
        usb_core_transfer_complete(0, USB_DIR_OUT, 0, 0);
        return true;
    }
    pthread_mutex_unlock(&lock);
    return false;
}

/* Called in "interrupt" context. Returns true if anything moved. */
static bool pump_ep(int ep, int dir)
{
    struct ep_state *e = &eps[ep][dir];

    pthread_mutex_lock(&lock);
    struct urb *u = e->head;
    if(!u || !enabled) {
        pthread_mutex_unlock(&lock);
        return false;
    }
    if(!e->active || e->halted) {
        urb_pop(e);
        pthread_mutex_unlock(&lock);
        ret_submit(u, -EPIPE, 0);
        return true;
    }

    struct dev_xfer *x = &e->x;

    if(u->iso) {
        /* one packet per service interval of real time */
        uint64_t now = now_ns();
        uint64_t period = (u->interval > 0 ? u->interval : 8) * 125000ull;
        if(e->next_iso_ns == 0 || now > e->next_iso_ns + 200 * 1000000ull)
            e->next_iso_ns = now;
        if(now < e->next_iso_ns) {
            pthread_mutex_unlock(&lock);
            return false;
        }
        e->next_iso_ns += period;

        struct iso_desc *d = &u->iso[u->iso_idx++];
        bool xdone = false;
        int xlen = 0;
        d->status = 0;
        d->actual = 0;
        if(x->busy) {
            xlen = x->len;
            if(dir == DIR_IN) {
                d->actual = MIN((uint32_t)x->len, d->length);
                if(d->offset + d->actual <= (uint32_t)u->length)
                    memcpy(u->buf + d->offset, x->ptr, d->actual);
                else
                    d->actual = 0;
            }
            else {
                d->actual = d->length;
                xlen = MIN((uint32_t)x->len, d->length);
                if(d->offset + xlen <= (uint32_t)u->length)
                    memcpy(x->ptr, u->buf + d->offset, xlen);
                else
                    xlen = 0;
            }
            x->busy = false;
            xdone = true;
        }
        bool udone = u->iso_idx >= u->npackets;
        int total = 0;
        if(udone) {
            urb_pop(e);
            if(!e->head)
                e->next_iso_ns = 0;
            for(int i = 0; i < u->npackets; i++)
                total += u->iso[i].actual;
        }
        pthread_mutex_unlock(&lock);
        if(udone)
            ret_submit(u, 0, total);
        if(xdone)
            usb_core_transfer_complete(ep, dir == DIR_IN ? USB_DIR_IN : USB_DIR_OUT,
                                       0, xlen);
        return true;
    }

    if(!x->busy) {
        pthread_mutex_unlock(&lock);
        return false;
    }

    int n = MIN(x->len - x->done, u->length - u->done);
    bool xdone, udone;
    if(dir == DIR_IN) {
        memcpy(u->buf + u->done, x->ptr + x->done, n);
        x->done += n;
        u->done += n;
        xdone = x->done == x->len;
        /* a short or empty last packet ends the host's transfer early */
        udone = u->done == u->length ||
                (xdone && (x->len == 0 || x->len % e->mps != 0));
    }
    else {
        memcpy(x->ptr + x->done, u->buf + u->done, n);
        x->done += n;
        u->done += n;
        udone = u->done == u->length;
        xdone = x->done == x->len ||
                (udone && (u->length == 0 || u->length % e->mps != 0 ||
                           (u->flags & URB_ZERO_PACKET)));
    }
    int xlen = x->done;
    int ulen = u->done;
    if(xdone)
        x->busy = false;
    if(udone)
        urb_pop(e);
    pthread_mutex_unlock(&lock);

    if(udone)
        ret_submit(u, 0, ulen);
    if(xdone)
        usb_core_transfer_complete(ep, dir == DIR_IN ? USB_DIR_IN : USB_DIR_OUT,
                                   0, xlen);
    return n > 0 || xdone || udone;
}

static void *pump_thread(void *arg)
{
    (void)arg;
    pthread_mutex_lock(&lock);
    for(;;) {
        while(!work) {
            if(iso_queued > 0 && enabled) {
                struct timespec ts;
                clock_gettime(CLOCK_REALTIME, &ts);
                ts.tv_nsec += 500000;
                if(ts.tv_nsec >= 1000000000) {
                    ts.tv_nsec -= 1000000000;
                    ts.tv_sec++;
                }
                pthread_cond_timedwait(&cond, &lock, &ts);
                break;
            }
            pthread_cond_wait(&cond, &lock);
        }
        work = false;
        bool reset = need_reset && enabled;
        if(reset)
            need_reset = false;
        pthread_mutex_unlock(&lock);

        sim_enter_irq_handler();
        if(reset) {
            DBG("bus reset");
            usb_core_bus_reset();
        }
        bool progress;
        do {
            progress = pump_control();
            for(int ep = 1; ep < USB_NUM_ENDPOINTS; ep++)
                for(int dir = 0; dir < 2; dir++)
                    progress |= pump_ep(ep, dir);
        } while(progress);
        sim_exit_irq_handler();

        pthread_mutex_lock(&lock);
    }
    return NULL;
}

static void fill_device(uint8_t *p)
{
    /* struct usbip_usb_device, 312 bytes */
    memset(p, 0, 312);
    strcpy((char *)p, "/sys/devices/rockbox-sim/usb1/" USBIP_BUSID);
    strcpy((char *)p + 256, USBIP_BUSID);
    wr32(p + 288, 1);                 /* busnum */
    wr32(p + 292, 2);                 /* devnum */
    wr32(p + 296, USBIP_SPEED_HIGH);
    wr16(p + 300, USB_VENDOR_ID);
    wr16(p + 302, USB_PRODUCT_ID);
    wr16(p + 304, 0x0100);            /* bcdDevice */
    p[306] = 0;                       /* class, per interface */
    p[307] = 0;
    p[308] = 0;
    p[309] = 0;                       /* bConfigurationValue */
#ifdef USB_ENABLE_IAP
    p[310] = 2;                       /* bNumConfigurations */
#else
    p[310] = 1;
#endif
    p[311] = 0;                       /* bNumInterfaces, the host asks the device */
}

static void flush_urbs(void)
{
    pthread_mutex_lock(&lock);
    for(int ep = 0; ep < USB_NUM_ENDPOINTS; ep++) {
        for(int dir = 0; dir < 2; dir++) {
            struct urb *u;
            while((u = urb_pop(&eps[ep][dir])))
                urb_free(u);
            eps[ep][dir].next_iso_ns = 0;
        }
    }
    ep0_stall = false;
    ctrl_abandoned = false;
    pthread_mutex_unlock(&lock);
}

static void urb_loop(int fd)
{
    uint8_t h[48];

    for(;;) {
        if(readn(fd, h, sizeof(h)) < 0)
            return;
        uint32_t cmd = rd32(h), seq = rd32(h + 4);
        uint32_t dir_in = rd32(h + 12), ep = rd32(h + 16);

        if(cmd == USBIP_CMD_SUBMIT) {
            struct urb *u = calloc(1, sizeof(*u));
            u->seqnum = seq;
            u->devid = rd32(h + 8);
            u->dir_in = dir_in;
            u->ep = ep;
            u->flags = rd32(h + 20);
            u->length = (int)rd32(h + 24);
            u->start_frame = (int)rd32(h + 28);
            u->npackets = (int)rd32(h + 32);
            u->interval = (int)rd32(h + 36);
            memcpy(u->setup, h + 40, 8);
            if(u->length < 0 || u->length > MAX_URB_LENGTH || ep >= USB_NUM_ENDPOINTS) {
                free(u);
                return;
            }
            u->buf = calloc(1, u->length ? u->length : 1);
            if(!dir_in && u->length > 0 && readn(fd, u->buf, u->length) < 0) {
                urb_free(u);
                return;
            }
            if(u->npackets > 0 && u->npackets <= MAX_ISO_PACKETS && ep != 0) {
                uint8_t *raw = malloc(16 * u->npackets);
                if(readn(fd, raw, 16 * u->npackets) < 0) {
                    free(raw);
                    urb_free(u);
                    return;
                }
                u->iso = calloc(u->npackets, sizeof(*u->iso));
                for(int i = 0; i < u->npackets; i++) {
                    u->iso[i].offset = rd32(raw + 16 * i);
                    u->iso[i].length = rd32(raw + 16 * i + 4);
                }
                free(raw);
            }
            else
                u->npackets = 0;
            DBG("urb seq=%u ep=%u%s len=%d iso=%d", seq, ep, dir_in ? "in" : "out",
                u->length, u->npackets);

            pthread_mutex_lock(&lock);
            urb_push(&eps[ep][ep == 0 ? DIR_OUT : (dir_in ? DIR_IN : DIR_OUT)], u);
            kick();
            pthread_mutex_unlock(&lock);
        }
        else if(cmd == USBIP_CMD_UNLINK) {
            uint32_t victim = rd32(h + 20);
            bool inflight = false;
            pthread_mutex_lock(&lock);
            struct urb *u = urb_remove(victim, &inflight);
            if(inflight)
                ctrl_abandoned = true;
            pthread_mutex_unlock(&lock);
            DBG("unlink seq=%u %s", victim, u ? "removed" : "already done");

            uint8_t r[48];
            memset(r, 0, sizeof(r));
            wr32(r, USBIP_RET_UNLINK);
            wr32(r + 4, seq);
            wr32(r + 20, u ? (uint32_t)-ECONNRESET : 0);
            pthread_mutex_lock(&tx_lock);
            writen(fd, r, sizeof(r));
            pthread_mutex_unlock(&tx_lock);
            if(u)
                urb_free(u);
        }
        else
            return;
    }
}

static void serve(int fd)
{
    uint8_t h[8];
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

    if(readn(fd, h, sizeof(h)) < 0)
        return;
    uint16_t op = h[2] << 8 | h[3];

    if(op == OP_REQ_DEVLIST) {
        uint8_t r[12 + 312];
        memset(r, 0, sizeof(r));
        wr16(r, USBIP_VERSION);
        wr16(r + 2, OP_REP_DEVLIST);
        wr32(r + 8, 1);
        fill_device(r + 12);
        writen(fd, r, sizeof(r));
        return;
    }
    if(op != OP_REQ_IMPORT)
        return;

    char busid[32];
    if(readn(fd, busid, sizeof(busid)) < 0)
        return;
    busid[31] = 0;
    uint8_t r[8 + 312];
    memset(r, 0, sizeof(r));
    wr16(r, USBIP_VERSION);
    wr16(r + 2, OP_REP_IMPORT);
    if(strcmp(busid, USBIP_BUSID) != 0 || attached) {
        wr32(r + 4, 1);
        writen(fd, r, 8);
        return;
    }
    fill_device(r + 8);
    if(writen(fd, r, sizeof(r)) < 0)
        return;

    /* the cable goes in */
    flush_urbs();
    pthread_mutex_lock(&tx_lock);
    sock = fd;
    pthread_mutex_unlock(&tx_lock);
    pthread_mutex_lock(&lock);
    need_reset = true;
    pthread_mutex_unlock(&lock);
    attached = true;
    DBG("host attached");
    sim_enter_irq_handler();
    usb_status_event(USB_INSERTED);
    sim_exit_irq_handler();

    urb_loop(fd);

    /* and comes out again */
    attached = false;
    pthread_mutex_lock(&tx_lock);
    sock = -1;
    pthread_mutex_unlock(&tx_lock);
    flush_urbs();
    DBG("host detached");
    sim_enter_irq_handler();
    usb_status_event(USB_EXTRACTED);
    sim_exit_irq_handler();
}

static void *listen_thread(void *arg)
{
    (void)arg;
    const char *bind_addr = getenv("RB_USBIP_BIND");
    const char *port = getenv("RB_USBIP_PORT");
    struct sockaddr_in sa;
    int one = 1;

    int ls = socket(AF_INET, SOCK_STREAM, 0);
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_port = htons(port ? atoi(port) : 3240);
    sa.sin_addr.s_addr = inet_addr(bind_addr ? bind_addr : "127.0.0.1");
    /* a simulator that is still shutting down may hold the port for a while */
    bool bound = false;
    for(int tries = 0; tries < 100 && !bound; tries++) {
        bound = bind(ls, (struct sockaddr *)&sa, sizeof(sa)) == 0;
        if(!bound) {
            if(errno != EADDRINUSE)
                break;
            usleep(100000);
        }
    }
    if(!bound || listen(ls, 4) < 0) {
        fprintf(stderr, "usbip: cannot listen on %s:%d: %s\n",
                bind_addr ? bind_addr : "127.0.0.1", ntohs(sa.sin_port),
                strerror(errno));
        return NULL;
    }
    fprintf(stderr, "usbip: virtual USB port on %s:%d, busid %s\n",
            bind_addr ? bind_addr : "127.0.0.1", ntohs(sa.sin_port), USBIP_BUSID);
    for(;;) {
        int fd = accept(ls, NULL, NULL);
        if(fd < 0) {
            if(errno == EINTR)
                continue;
            break;
        }
        serve(fd);
        close(fd);
    }
    return NULL;
}

/* called once from usb_init_device() */
void usbip_start(void)
{
    pthread_t t;
    if(started)
        return;
    started = true;
    debug = getenv("RB_USBIP_DEBUG") != NULL;
    pthread_create(&t, NULL, pump_thread, NULL);
    pthread_detach(t);
    pthread_create(&t, NULL, listen_thread, NULL);
    pthread_detach(t);
}

bool usbip_attached(void)
{
    return attached;
}

/*** the usb_drv interface ***/

void usb_drv_startup(void)
{
}

void usb_drv_init(void)
{
    pthread_mutex_lock(&lock);
    for(int ep = 0; ep < USB_NUM_ENDPOINTS; ep++) {
        for(int dir = 0; dir < 2; dir++) {
            struct ep_state *e = &eps[ep][dir];
            e->active = ep == 0;
            e->halted = false;
            e->x.busy = false;
            e->type = ep == 0 ? USB_ENDPOINT_XFER_CONTROL : -1;
            e->mps = 64;
            e->next_iso_ns = 0;
            usb_drv_ep_specs[ep].type[dir] =
                ep == 0 ? USB_ENDPOINT_XFER_CONTROL : USB_ENDPOINT_TYPE_ANY;
        }
    }
    ep0_stall = false;
    enabled = true;
    need_reset = true;
    enable_ns = now_ns();
    kick();
    pthread_mutex_unlock(&lock);
    DBG("controller on");
}

void usb_drv_exit(void)
{
    pthread_mutex_lock(&lock);
    enabled = false;
    for(int ep = 0; ep < USB_NUM_ENDPOINTS; ep++)
        for(int dir = 0; dir < 2; dir++) {
            eps[ep][dir].x.busy = false;
            eps[ep][dir].active = false;
        }
    pthread_mutex_unlock(&lock);
    DBG("controller off");
}

void usb_drv_ep_init(const struct usb_drv_ep_alloc_ctx *ctx, int ep)
{
    int num = EP_NUM(ep), dir = EP_DIR(ep);
    pthread_mutex_lock(&lock);
    struct ep_state *e = &eps[num][dir];
    e->type = ctx->type[num][dir];
    e->mps = ctx->max_packet_size[num][dir];
    if(e->mps <= 0)
        e->mps = e->type == USB_ENDPOINT_XFER_ISOC ? 1024 : 512;
    e->active = true;
    e->halted = false;
    e->x.busy = false;
    e->next_iso_ns = 0;
    kick();
    pthread_mutex_unlock(&lock);
    DBG("ep %d%s on, type %d, mps %d", num, dir == DIR_IN ? "in" : "out",
        e->type, e->mps);
}

void usb_drv_ep_deinit(const struct usb_drv_ep_alloc_ctx *ctx, int ep)
{
    (void)ctx;
    int num = EP_NUM(ep), dir = EP_DIR(ep);
    if(num == 0)
        return;
    pthread_mutex_lock(&lock);
    eps[num][dir].active = false;
    eps[num][dir].x.busy = false;
    kick();
    pthread_mutex_unlock(&lock);
}

static int start_xfer(int endpoint, int dir, void *ptr, int length)
{
    int num = EP_NUM(endpoint);
    if(num >= USB_NUM_ENDPOINTS)
        return -1;
    pthread_mutex_lock(&lock);
    struct dev_xfer *x = &eps[num][dir].x;
    x->ptr = ptr;
    x->len = length;
    x->done = 0;
    x->busy = true;
    kick();
    pthread_mutex_unlock(&lock);
    return 0;
}

int usb_drv_send_nonblocking(int endpoint, void *ptr, int length)
{
    return start_xfer(endpoint, DIR_IN, ptr, length);
}

int usb_drv_recv_nonblocking(int endpoint, void *ptr, int length)
{
    return start_xfer(endpoint, DIR_OUT, ptr, length);
}

static int wait_xfer(int endpoint, int dir)
{
    struct dev_xfer *x = &eps[EP_NUM(endpoint)][dir].x;
    long end = current_tick + 10 * HZ;
    while(x->busy) {
        if(TIME_AFTER(current_tick, end) || !enabled)
            return -1;
        sleep(1);
    }
    return 0;
}

int usb_drv_send(int endpoint, void *ptr, int length)
{
    if(start_xfer(endpoint, DIR_IN, ptr, length) < 0)
        return -1;
    return wait_xfer(endpoint, DIR_IN);
}

int usb_drv_recv_blocking(int endpoint, void *ptr, int length)
{
    if(start_xfer(endpoint, DIR_OUT, ptr, length) < 0)
        return -1;
    return wait_xfer(endpoint, DIR_OUT);
}

void usb_drv_stall(int endpoint, bool stall, bool in)
{
    int num = EP_NUM(endpoint);
    pthread_mutex_lock(&lock);
    if(num == 0) {
        if(stall)
            ep0_stall = true;
    }
    else
        eps[num][in ? DIR_IN : DIR_OUT].halted = stall;
    kick();
    pthread_mutex_unlock(&lock);
    DBG("ep %d%s %s", num, in ? "in" : "out", stall ? "stalled" : "unstalled");
}

bool usb_drv_stalled(int endpoint, bool in)
{
    int num = EP_NUM(endpoint);
    return num == 0 ? false : eps[num][in ? DIR_IN : DIR_OUT].halted;
}

void usb_drv_reset_endpoint(int endpoint, bool send)
{
    pthread_mutex_lock(&lock);
    eps[EP_NUM(endpoint)][send ? DIR_IN : DIR_OUT].x.busy = false;
    pthread_mutex_unlock(&lock);
}

void usb_drv_cancel_all_transfers(void)
{
    bool was[USB_NUM_ENDPOINTS][2];
    pthread_mutex_lock(&lock);
    for(int ep = 1; ep < USB_NUM_ENDPOINTS; ep++)
        for(int dir = 0; dir < 2; dir++) {
            was[ep][dir] = eps[ep][dir].x.busy;
            eps[ep][dir].x.busy = false;
        }
    pthread_mutex_unlock(&lock);
    /* as the hardware drivers do: report the aborted transfers */
    for(int ep = 1; ep < USB_NUM_ENDPOINTS; ep++)
        for(int dir = 0; dir < 2; dir++)
            if(was[ep][dir])
                usb_core_transfer_complete(ep, dir == DIR_IN ? USB_DIR_IN : USB_DIR_OUT,
                                           -1, 0);
}

bool usb_drv_powered(void)
{
    return attached;
}

bool usb_drv_connected(void)
{
    return attached;
}

int usb_drv_port_speed(void)
{
    return 1; /* high speed */
}

void usb_drv_set_test_mode(int mode)
{
    (void)mode;
}

int usb_drv_get_frame_number(void)
{
    return (int)(((now_ns() - enable_ns) / 1000000ull) & 0x7ff);
}
