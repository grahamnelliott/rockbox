/***************************************************************************
 *             __________               __   ___.
 *   Open      \______   \ ____   ____ |  | _\_ |__   _______  ___
 *   Source     |       _//  _ \_/ ___\|  |/ /| __ \ /  _ \  \/  /
 *   Jukebox    |    |   (  <_> )  \___|    < | \_\ (  <_> > <  <
 *   Firmware   |____|_  /\____/ \___  >__|_ \|___  /\____/__/\_ \
 *                     \/            \/     \/    \/            \/
 *
 * Target glue for the simulator's virtual USB port (SIM_VIRTUAL_USB):
 * what a hardware target provides around its USB controller, plus a disk
 * for the mass storage driver.
 *
 * The simulator keeps its files in a host directory, so there is no block
 * device to hand to a USB host. When the host takes the disk, a helper
 * (RB_USB_DISK_HOOK) packs that directory into a FAT image; the image is
 * served sector by sector; when the host lets go, the helper unpacks it
 * again.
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
#include <fcntl.h>
#include <unistd.h>
#include <sys/types.h>
#include <sys/stat.h>

#include "config.h"
#include "system.h"
#include "kernel.h"
#include "usb.h"
#include "usb_core.h"
#include "usb_drv.h"
#include "storage.h"
#include "disk.h"

#define SIM_SECTOR_SIZE 512

/* usb-drv-usbip.c */
void usbip_start(void);
bool usbip_attached(void);

/* system-sdl.c */
extern const char *sim_root_dir;

static int img_fd = -1;
static uint64_t img_sectors;

void usb_init_device(void)
{
    usbip_start();
}

void usb_enable(bool on)
{
    if(on)
        usb_core_init();
    else
        usb_core_exit();
}

void usb_attach(void)
{
}

int usb_detect(void)
{
    return usbip_attached() ? USB_INSERTED : USB_EXTRACTED;
}

#ifdef HAVE_USB_CHARGING_ENABLE
void usb_charging_maxcurrent_change(int maxcurrent)
{
    static int last = -1;
    if(maxcurrent != last && getenv("RB_USBIP_DEBUG"))
        fprintf(stderr, "usbip: charge current limit %d mA\n", maxcurrent);
    last = maxcurrent;
}
#endif

/*** the disk ***/

static const char *image_path(void)
{
    const char *p = getenv("RB_USB_DISK_IMAGE");
    return p ? p : "usbdisk.img";
}

static void run_hook(const char *what)
{
    const char *hook = getenv("RB_USB_DISK_HOOK");
    char cmd[2048];
    if(!hook)
        return;
    snprintf(cmd, sizeof(cmd), "'%s' %s '%s' '%s'", hook, what, image_path(),
             sim_root_dir);
    int rc = system(cmd);
    if(rc != 0)
        fprintf(stderr, "usb-sim: disk hook \"%s\" failed (%d)\n", what, rc);
}

/* the host is about to own the disk: every thread has let go of its files */
void sim_usb_storage_begin(void)
{
    struct stat st;

    run_hook("begin");
    img_fd = (open)(image_path(), O_RDWR);
    if(img_fd < 0 || fstat(img_fd, &st) < 0) {
        fprintf(stderr, "usb-sim: no disk image at %s: %s\n", image_path(),
                strerror(errno));
        img_sectors = 0;
        return;
    }
    img_sectors = st.st_size / SIM_SECTOR_SIZE;
    fprintf(stderr, "usb-sim: host has the disk (%s, %llu sectors)\n", image_path(),
            (unsigned long long)img_sectors);
}

/* the host is done: put its changes back before the threads return */
void sim_usb_storage_end(void)
{
    if(img_fd >= 0) {
        fsync(img_fd);
        (close)(img_fd);
        img_fd = -1;
    }
    run_hook("end");
    fprintf(stderr, "usb-sim: disk returned to Rockbox\n");
}

int storage_read_sectors(IF_MD(int drive,) sector_t start, int count, void *buf)
{
    IF_MD((void)drive;)
    if(img_fd < 0 || start + count > img_sectors)
        return -1;
    ssize_t want = (ssize_t)count * SIM_SECTOR_SIZE;
    return pread(img_fd, buf, want, (off_t)start * SIM_SECTOR_SIZE) == want ? 0 : -1;
}

int storage_write_sectors(IF_MD(int drive,) sector_t start, int count, const void *buf)
{
    IF_MD((void)drive;)
    if(img_fd < 0 || start + count > img_sectors)
        return -1;
    ssize_t want = (ssize_t)count * SIM_SECTOR_SIZE;
    return pwrite(img_fd, buf, want, (off_t)start * SIM_SECTOR_SIZE) == want ? 0 : -1;
}

void sim_storage_get_info(struct storage_info *info)
{
    memset(info, 0, sizeof(*info));
    info->sector_size = SIM_SECTOR_SIZE;
    info->num_sectors = img_sectors;
    info->vendor = "Rockbox";
    info->product = "Virtual iPod";
    info->revision = "0.00";
}

int disk_get_sector_multiplier(IF_MD_NONVOID(int drive))
{
    IF_MD((void)drive;)
    return 1;
}

bool disk_present(IF_MD_NONVOID(int drive))
{
    IF_MD((void)drive;)
    return true;
}

#if CONFIG_STORAGE_HAS(ATA)
unsigned short *ata_get_identify(void)
{
    static unsigned short identify[256];
    return identify;
}
#endif
