// SPDX-License-Identifier: GPL-3.0-only
//
// A board for Klipper's own microcontroller code, compiled as an ordinary program (tests only).
//
// The console, the timers and main() are adapted from Klipper's src/linux/console.c,
// src/linux/main.c and src/simulator/timer.c:
//   Copyright (C) 2017-2021  Kevin O'Connor <kevin@koconnor.net>
//   Those files may be distributed under the terms of the GNU GPLv3 license.
// Modified for klipper-kiln, 2026-12-28.
// So this file is under the GNU GPL, version 3 only, and not under this repository's own licence.
// The text is in COPYING.GPLv3. It is never part of what runs on the kiln.
//
// Runs Klipper's unmodified sources sched.c/command.c/basecmd.c/gpiocmds.c/
// spicmds.c/thermocouple.c/adccmds.c as a host process behind a pty, with a
// simulated kiln on the pins. Two instances (expander + "host" MCU) share one
// kiln through an mmap()ed file, so the TC and the SSR really are on
// different MCUs, as on the real machine.
//   PA0=SSR  PA1=contactor coil  PA6=heatsink NTC (ADC)  spidev0.0=MAX31856
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <pty.h> // openpty
#else
#include <util.h> // openpty
#endif
#include "autoconf.h"
#include "board/gpio.h"
#include "board/irq.h"
#include "board/misc.h"
#include "board/timer_irq.h"
#include "command.h"
#include "sched.h"
#include "kiln_plant.h"

DECL_CONSTANT_STR("MCU", "sil");
DECL_CONSTANT("ADC_MAX", 4095);
DECL_ENUMERATION_RANGE("pin", "PA0", 0, 8);
DECL_ENUMERATION_RANGE("pin", "gpio0", 100, 30);
DECL_ENUMERATION("spi_bus", "spidev0.0", 0);

static struct plant *P;
static int owner, tty = -1;
static char **orig_argv;

static double
now_s(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

// ---- pins + thermal model (only the process that owns the SSR integrates)
static void
plant_step(void)
{
    if (!owner)
        return;
    double t = now_s(), dt = t - P->t_last;
    if (dt < .001)
        return;
    P->t_last = t;
    int ssr = P->ssr || P->ssr_welded;
    double p = (ssr && P->coil) ? P->power : 0.;
    if (p) P->mains_on_s += dt;
    P->temp += dt * (p - P->loss * (P->temp - P->ambient)) / P->mass;
}

static void
pin_write(uint8_t pin, uint8_t val)
{
    if (!owner || pin > 1)
        return;
    plant_step();
    volatile int32_t *st = pin ? &P->coil : &P->ssr;
    if (*st != !!val) {
        *st = !!val;
        if (pin) P->coil_changes++; else P->ssr_changes++;
        if (!val) { if (pin) P->coil_open_at = now_s(); else P->ssr_off_at = now_s(); }
    }
}
static uint8_t pinstate[256];
struct gpio_out gpio_out_setup(uint8_t pin, uint8_t val) {
    pinstate[pin] = !!val; pin_write(pin, val);
    return (struct gpio_out){.pin=pin};
}
void gpio_out_reset(struct gpio_out g, uint8_t val) { gpio_out_write(g, val); }
void gpio_out_write(struct gpio_out g, uint8_t val) {
    pinstate[g.pin] = !!val; pin_write(g.pin, val);
}
void gpio_out_toggle_noirq(struct gpio_out g) {
    gpio_out_write(g, !pinstate[g.pin]);
}
void gpio_out_toggle(struct gpio_out g) { gpio_out_toggle_noirq(g); }

struct gpio_adc gpio_adc_setup(uint8_t pin) {
    return (struct gpio_adc){.pin=pin};
}
uint32_t gpio_adc_sample(struct gpio_adc g) { return 0; }
uint16_t gpio_adc_read(struct gpio_adc g) { return P->heatsink_adc; }
void gpio_adc_cancel_sample(struct gpio_adc g) { }

struct spi_config spi_setup(uint32_t bus, uint8_t mode, uint32_t rate) {
    return (struct spi_config){ };
}
void spi_prepare(struct spi_config config) { }
// MAX31856 with a real register file: it only converts when CR0 says so, only
// reports an open input when OCFAULT is set, and loses its settings when
// tc_mode==TC_RESET (a supply glitch) until somebody writes them again.
static uint8_t tcreg[16] = { 0x00, 0x03, 0xff };
void
spi_transfer(struct spi_config config, uint8_t receive_data
             , uint8_t len, uint8_t *data)
{
    if (P->tc_mode == TC_RESET) {
        memset(tcreg, 0, sizeof(tcreg)); tcreg[1] = 0x03; tcreg[2] = 0xff;
        P->tc_mode = TC_OK;
    }
    int reg = data[0] & 0x0f, i;
    if (data[0] & 0x80) {
        for (i = 1; i < len; i++, reg = (reg + 1) & 0x0f)
            if (reg < 12)
                tcreg[reg] = data[i];
        return;
    }
    if (reg == 0x0c && (tcreg[0] & 0x80)) { // converting: 19 bit, 2^-7 C
        if (P->tc_mode != TC_FROZEN)
            P->tc_last = P->temp + P->tc_bias
                + P->tc_noise * (rand() / (double)RAND_MAX - .5);
        uint32_t v = ((uint32_t)(int32_t)lround(P->tc_last / .0078125)) << 5;
        tcreg[12] = v >> 16; tcreg[13] = v >> 8; tcreg[14] = v;
    }
    tcreg[15] = (P->tc_mode == TC_OPEN && (tcreg[0] & 0x30)) ? 0x01 : 0;
    if (receive_data && P->tc_mode == TC_WIRE)      // data wire off, reads low
        memset(data, 0, len);
    else if (receive_data)
        for (i = 1; i < len; i++, reg = (reg + 1) & 0x0f)
            data[i] = tcreg[reg];
}

// ---- timers (poll mode, as src/simulator/timer.c)
static uint32_t next_wake_time;
static double t_start; // like real hardware, the counter starts at zero
uint32_t timer_read_time(void) {
    return (uint32_t)(uint64_t)((now_s() - t_start) * CONFIG_CLOCK_FREQ);
}
void timer_kick(void) { next_wake_time = timer_read_time(); }
void timer_init(void) { timer_kick(); }
DECL_INIT(timer_init);
void irq_disable(void) { }
void irq_enable(void) { }
irqstatus_t irq_save(void) { return 0; }
void irq_restore(irqstatus_t flag) { }
void
irq_poll(void)
{
    uint32_t now = timer_read_time();
    if (!timer_is_before(now, next_wake_time))
        next_wake_time = timer_dispatch_many();
}

// ---- console (as src/linux/console.c)
static struct task_wake console_wake;
static uint8_t receive_buf[4096];
static int receive_pos;
void *console_receive_buffer(void) { return receive_buf; }

void
irq_wait(void)
{
    struct pollfd pfd = { .fd = tty, .events = POLLIN };
    int32_t us = (int32_t)(next_wake_time - timer_read_time())
                  / (CONFIG_CLOCK_FREQ / 1000000);
    if (us > 1500) {
        if (poll(&pfd, 1, 1) > 0) {
            if (pfd.revents & POLLIN)
                sched_wake_task(&console_wake);
            else
                usleep(1000);
        }
    } else if (us > 100)
        usleep(50);
    plant_step();
    irq_poll();
}

void
console_task(void)
{
    if (!sched_check_wake(&console_wake))
        return;
    int ret = read(tty, &receive_buf[receive_pos]
                   , sizeof(receive_buf) - receive_pos);
    if (ret < 0)
        ret = 0;
    int len = receive_pos + ret;
    uint_fast8_t pop_count, msglen = len > MESSAGE_MAX ? MESSAGE_MAX : len;
    ret = command_find_and_dispatch(receive_buf, msglen, &pop_count);
    if (ret) {
        len -= pop_count;
        if (len) {
            memmove(receive_buf, &receive_buf[pop_count], len);
            sched_wake_task(&console_wake);
        }
    }
    receive_pos = len;
}
DECL_TASK(console_task);

void
console_sendf(const struct command_encoder *ce, va_list args)
{
    uint8_t buf[MESSAGE_MAX];
    uint_fast8_t msglen = command_encode_and_frame(buf, ce, args);
    if (write(tty, buf, msglen) < 0 && errno != EAGAIN)
        perror("write");
}

void
command_config_reset(uint32_t *args)
{
    if (! sched_is_shutdown())
        shutdown("config_reset only available when shutdown");
    execv(orig_argv[0], orig_argv);
}
DECL_COMMAND_FLAGS(command_config_reset, HF_IN_SHUTDOWN, "config_reset");

int
main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: %s <pty> <plant file> <owner 0|1>\n", argv[0]);
        return 1;
    }
    orig_argv = argv;
    t_start = now_s();
    owner = atoi(argv[3]);
    int pf = open(argv[2], O_RDWR | O_CLOEXEC);
    P = mmap(NULL, sizeof(*P), PROT_READ | PROT_WRITE, MAP_SHARED, pf, 0);
    if (P == MAP_FAILED) { perror("mmap"); return 1; }
    if (owner) { P->t_last = now_s(); P->ssr = P->coil = 0; }
    int sfd;
    struct termios ti;
    memset(&ti, 0, sizeof(ti));
    cfmakeraw(&ti);
    if (openpty(&tty, &sfd, NULL, &ti, NULL)) { perror("openpty"); return 1; }
    fcntl(tty, F_SETFL, O_NONBLOCK);
    fcntl(tty, F_SETFD, FD_CLOEXEC);
    fcntl(sfd, F_SETFD, FD_CLOEXEC);
    unlink(argv[1]);
    if (symlink(ttyname(sfd), argv[1])) { perror("symlink"); return 1; }
    sched_main();
    return 0;
}
