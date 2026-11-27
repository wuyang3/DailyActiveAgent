/* Experimental, process-local ingress compatibility for cua-driver 0.6.8.
 * Compatibility only handles driver events in the explicitly named window.
 * U0 additionally observes non-driver input there, for evidence only.
 * It never controls a device or moves the physical pointer.
 */
#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <IOKit/hidsystem/IOLLEvent.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <limits.h>
#include <string.h>
#include <unistd.h>
#include <mach-o/dyld.h>
#include <dlfcn.h>
#include <stdbool.h>
#include <time.h>

@interface NSWindow (PhoneAgentSDL)
- (void *)findSDLWindow;
@end

static NSUInteger (*originalPressedButtons)(id, SEL);
static _Atomic NSUInteger virtualButtons;
static pid_t driverPID;
static NSString *targetTitle;
static id monitor;
static NSString *lastIdentity;
static FILE *trace;
static NSEvent *(*originalNextEvent)(id, SEL, NSEventMask, NSDate *, NSRunLoopMode, BOOL);
static void (*originalSendEvent)(id, SEL, NSEvent *);
static NSString *lastKeyIdentity;
static bool (*setSDLFocus)(void *);
static void *(*getSDLFocus)(void);
static uint16_t (*getSDLModifiers)(void);
static void (*setSDLModifiers)(uint16_t);
static uint16_t priorModifiers;
static BOOL restoreModifiers;
static NSEvent *modifiedKeyEvent;

// Evidence only: no global monitor, event mutation, SDL setter or device I/O.
// Boundary checked against SDL release-3.4.12 Cocoa_PumpEventsUntilDate and
// SDL3Cocoa_WindowListener mouseDown: (SDL_cocoaevents.m/SDL_cocoawindow.m):
// https://github.com/libsdl-org/SDL/tree/release-3.4.12/src/video/cocoa
// "mirror_manual" means received non-driver input; retain the source PID so
// U0 can distinguish hardware events from other locally posted input.
static FILE *manualTrace;
static NSMutableSet<NSNumber *> *manualButtons;
static NSMutableSet<NSNumber *> *manualDraggedButtons;
static NSMutableSet<NSNumber *> *manualKeys;
static BOOL manualWheel[2]; // native gesture and momentum have separate ends
static __weak NSWindow *manualWindow;
static BOOL manualInitialIdleProven;

static uint64_t monotonicNS(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000000ULL + (uint64_t)now.tv_nsec;
}

// Bootstrap only, then permanently disabled. Read actual Quartz key/button
// state, bracketing the scan with the source event counter to reject a torn
// snapshot. A held startup key cannot be cleared by an unrelated mouse release.
// https://developer.apple.com/documentation/coregraphics/cgeventsource
static void captureManualInitialState(void) {
    if (!manualTrace || manualInitialIdleProven) return;
    CGEventSourceStateID source = kCGEventSourceStateCombinedSessionState;
    uint32_t before = CGEventSourceCounterForEventType(source, kCGAnyInputEventType);
    NSUInteger keys = 0, buttons = 0;
    for (CGKeyCode key = 0; key < 128; ++key) {
        // Caps Lock is a toggle, not a persistent physical hold.
        if (key != 57 && CGEventSourceKeyState(source, key)) ++keys;
    }
    for (CGMouseButton button = 0; button < 32; ++button) {
        if (CGEventSourceButtonState(source, button)) ++buttons;
    }
    BOOL stable = before == CGEventSourceCounterForEventType(source, kCGAnyInputEventType);
    BOOL idle = stable && !keys && !buttons && !manualButtons.count && !manualKeys.count &&
        !manualWheel[0] && !manualWheel[1];
    NSData *data = [NSJSONSerialization dataWithJSONObject:@{
        @"action": @"input_observer_state", @"source": @"mirror_manual",
        @"pid": @(getpid()), @"window_title": targetTitle,
        @"monotonic_ns": @(monotonicNS()), @"held_keys": @(keys), @"held_buttons": @(buttons),
        @"stable": @(stable), @"initial_idle": @(idle)
    } options:0 error:nil];
    if (data) {
        fwrite(data.bytes, 1, data.length, manualTrace);
        fputc('\n', manualTrace);
        fflush(manualTrace);
        manualInitialIdleProven = idle;
    }
}

static void writeManualEntry(NSString *kind, NSString *phase, NSEvent *event,
                             NSDictionary *details) {
    NSMutableDictionary *entry = [@{
        @"action": @"input", @"source": @"mirror_manual",
        @"monotonic_ns": @(monotonicNS()), @"kind": kind, @"phase": phase,
        @"window_id": @(event.windowNumber), @"type": @(event.type),
        @"source_pid": event.CGEvent ?
            @(CGEventGetIntegerValueField(event.CGEvent, kCGEventSourceUnixProcessID)) : @(-1),
        @"active": @(manualButtons.count || manualKeys.count || manualWheel[0] || manualWheel[1])
    } mutableCopy];
    [entry addEntriesFromDictionary:details];
    NSData *data = [NSJSONSerialization dataWithJSONObject:entry options:0 error:nil];
    if (data) {
        fwrite(data.bytes, 1, data.length, manualTrace);
        fputc('\n', manualTrace);
        fflush(manualTrace);
    }
}

static void observeManualWheel(NSEvent *event, BOOL inside, NSUInteger stream,
                                NSEventPhase phase) {
    BOOL moving = event.scrollingDeltaX != 0 || event.scrollingDeltaY != 0;
    BOOL ending = (phase & (NSEventPhaseEnded | NSEventPhaseCancelled)) != 0;
    NSDictionary *details = @{@"momentum": @(stream == 1), @"native_phase": @(phase)};
    if (phase == NSEventPhaseNone) {
        // Conventional wheels provide no hold/release indication. Each tick
        // is a discrete interval; never invent a timeout-based gesture end.
        if (!inside || !moving) return;
        manualWheel[stream] = YES;
        writeManualEntry(@"wheel", @"start", event, details);
        manualWheel[stream] = NO;
        writeManualEntry(@"wheel", @"end", event, details);
        return;
    }
    if (!manualWheel[stream] && inside && !ending &&
        ((phase & NSEventPhaseBegan) || moving)) {
        manualWheel[stream] = YES;
        writeManualEntry(@"wheel", @"start", event, details);
    }
    if (manualWheel[stream] && ending) {
        manualWheel[stream] = NO;
        writeManualEntry(@"wheel", @"end", event, details);
    }
}

static NSEventModifierFlags manualModifierMask(unsigned short key, NSEventModifierFlags flags) {
    // Device-specific bits distinguish releasing one Shift while the other is
    // still held. These public masks come from Apple's IOLLEvent.h.
    NSEventModifierFlags side = 0, group = 0;
    switch (key) {
        case 56: side = NX_DEVICELSHIFTKEYMASK; group = NSEventModifierFlagShift; break;
        case 60: side = NX_DEVICERSHIFTKEYMASK; group = NSEventModifierFlagShift; break;
        case 59: side = NX_DEVICELCTLKEYMASK; group = NSEventModifierFlagControl; break;
        case 62: side = NX_DEVICERCTLKEYMASK; group = NSEventModifierFlagControl; break;
        case 58: side = NX_DEVICELALTKEYMASK; group = NSEventModifierFlagOption; break;
        case 61: side = NX_DEVICERALTKEYMASK; group = NSEventModifierFlagOption; break;
        case 55: side = NX_DEVICELCMDKEYMASK; group = NSEventModifierFlagCommand; break;
        case 54: side = NX_DEVICERCMDKEYMASK; group = NSEventModifierFlagCommand; break;
        case 63: return NSEventModifierFlagFunction;
        default: return 0; // Caps Lock and unknown toggles are discrete edges
    }
    NSEventModifierFlags sides = NX_DEVICELSHIFTKEYMASK | NX_DEVICERSHIFTKEYMASK |
        NX_DEVICELCTLKEYMASK | NX_DEVICERCTLKEYMASK | NX_DEVICELALTKEYMASK |
        NX_DEVICERALTKEYMASK | NX_DEVICELCMDKEYMASK | NX_DEVICERCMDKEYMASK;
    return flags & sides ? side : group;
}

static void observeManualEvent(NSEvent *event) {
    if (!manualTrace) return;
    switch (event.type) {
        case NSEventTypeLeftMouseDown: case NSEventTypeLeftMouseUp:
        case NSEventTypeRightMouseDown: case NSEventTypeRightMouseUp:
        case NSEventTypeOtherMouseDown: case NSEventTypeOtherMouseUp:
        case NSEventTypeLeftMouseDragged: case NSEventTypeRightMouseDragged:
        case NSEventTypeOtherMouseDragged: case NSEventTypeScrollWheel:
        case NSEventTypeKeyDown: case NSEventTypeKeyUp: case NSEventTypeFlagsChanged: break;
        default: return; // includes plain mouse motion and window/title events
    }
    CGEventRef cg = event.CGEvent;
    if (cg && CGEventGetIntegerValueField(cg, kCGEventSourceUnixProcessID) == driverPID) return;
    NSWindow *target = nil;
    for (NSWindow *window in [NSApp windows]) {
        if ([window.title isEqualToString:targetTitle]) {
            if (target) return;
            target = window;
        }
    }
    if (!target || event.window != target ||
        ![target respondsToSelector:@selector(findSDLWindow)] || ![target findSDLWindow]) return;
    if (manualWindow && manualWindow != target) {
        // Do not silently close held input when a window is replaced.
        // A new mirror/observer instance is required for a clean interval.
        return;
    }
    manualWindow = target;
    if (!manualButtons) {
        manualButtons = [NSMutableSet set];
        manualDraggedButtons = [NSMutableSet set];
        manualKeys = [NSMutableSet set];
    }
    BOOL inside = target.contentView &&
        NSMouseInRect(event.locationInWindow, target.contentView.frame, NO);
    if (event.type == NSEventTypeScrollWheel) {
        if (event.phase != NSEventPhaseNone) {
            observeManualWheel(event, inside, 0, event.phase);
        }
        if (event.momentumPhase != NSEventPhaseNone) {
            observeManualWheel(event, inside, 1, event.momentumPhase);
        }
        if (event.phase == NSEventPhaseNone && event.momentumPhase == NSEventPhaseNone) {
            observeManualWheel(event, inside, 0, NSEventPhaseNone);
        }
        return;
    }
    if (event.type == NSEventTypeKeyDown || event.type == NSEventTypeKeyUp ||
        event.type == NSEventTypeFlagsChanged) {
        // Read the receiver only. Background Cua focus repair remains solely
        // in the original driver branch below.
        if (!getSDLFocus || getSDLFocus() != [target findSDLWindow]) return;
        NSNumber *key = @(event.keyCode);
        NSDictionary *details = @{@"key_code": key}; // never log typed text
        BOOL down = event.type == NSEventTypeKeyDown;
        if (event.type == NSEventTypeFlagsChanged) {
            NSEventModifierFlags mask = manualModifierMask(event.keyCode, event.modifierFlags);
            if (!mask) {
                [manualKeys addObject:key];
                writeManualEntry(@"keyboard", @"start", event, details);
                [manualKeys removeObject:key];
                writeManualEntry(@"keyboard", @"end", event, details);
                return;
            }
            down = (event.modifierFlags & mask) != 0;
        }
        if (down && ![manualKeys containsObject:key]) {
            [manualKeys addObject:key];
            writeManualEntry(@"keyboard", @"start", event, details);
        } else if (!down && [manualKeys containsObject:key]) {
            [manualKeys removeObject:key];
            writeManualEntry(@"keyboard", @"end", event, details);
        }
        return;
    }
    NSNumber *button = @(event.buttonNumber);
    BOOL down = event.type == NSEventTypeLeftMouseDown || event.type == NSEventTypeRightMouseDown ||
        event.type == NSEventTypeOtherMouseDown;
    BOOL up = event.type == NSEventTypeLeftMouseUp || event.type == NSEventTypeRightMouseUp ||
        event.type == NSEventTypeOtherMouseUp;
    if (down && inside && ![manualButtons containsObject:button]) {
        [manualButtons addObject:button];
        writeManualEntry(@"mouse", @"start", event, @{@"button": button});
    } else if (up && [manualButtons containsObject:button]) {
        BOOL dragged = [manualDraggedButtons containsObject:button];
        [manualButtons removeObject:button];
        [manualDraggedButtons removeObject:button];
        writeManualEntry(@"mouse", @"end", event, @{@"button": button, @"dragged": @(dragged)});
    } else if (!down && !up && [manualButtons containsObject:button] &&
               ![manualDraggedButtons containsObject:button]) {
        [manualDraggedButtons addObject:button];
        writeManualEntry(@"mouse", @"update", event, @{@"button": button, @"dragged": @YES});
    }
}

static void dispatchReceivedEvent(id app, SEL selector, NSEvent *event) {
    originalSendEvent(app, selector, event);
    if (restoreModifiers && event == modifiedKeyEvent) {
        setSDLModifiers(priorModifiers);
        restoreModifiers = NO;
        modifiedKeyEvent = nil;
    }
}

// SDL pumps the returned event before NSApplication's local monitors run.
// Establish receiver focus and per-event modifiers at this boundary.
// No WindowServer activation, window ordering or global input event is issued.
static NSEvent *nextReceivedEvent(id app, SEL selector, NSEventMask mask,
                                 NSDate *until, NSRunLoopMode mode, BOOL dequeue) {
    for (;;) {
        NSEvent *event = originalNextEvent(app, selector, mask, until, mode, dequeue);
        if (event && dequeue) {
            observeManualEvent(event);
            captureManualInitialState();
        }
        if (!event || !dequeue || (event.type != NSEventTypeKeyDown &&
            event.type != NSEventTypeKeyUp && event.type != NSEventTypeFlagsChanged)) return event;
        CGEventRef cg = event.CGEvent;
        if (!cg || CGEventGetIntegerValueField(cg, kCGEventSourceUnixProcessID) != driverPID) return event;
        NSWindow *target = nil;
        for (NSWindow *window in [NSApp windows]) {
            if ([window.title isEqualToString:targetTitle]) {
                if (target) return event;
                target = window;
            }
        }
        if (!target || (event.window && event.window != target)) return event;
        if (!getSDLFocus || !setSDLModifiers || !getSDLModifiers ||
            ![target respondsToSelector:@selector(findSDLWindow)]) return event;
        void *receiver = [target findSDLWindow];
        if (!receiver) return event;
        NSString *identity = [NSString stringWithFormat:@"%llu:%lu:%hu:%lu",
            (unsigned long long)CGEventGetTimestamp(cg), (unsigned long)event.type,
            event.keyCode, (unsigned long)event.modifierFlags];
        if ([identity isEqualToString:lastKeyIdentity]) continue;
        lastKeyIdentity = identity;
        if (getSDLFocus() != receiver) {
            if (setSDLFocus) {
                if (!setSDLFocus(receiver)) return event;
            } else {
                // Dynamic SDL builds may hide the internal focus setter.
                // The Cocoa listener enters that same receiver-only path.
                id listener = target.delegate;
                if (![NSStringFromClass([listener class]) isEqualToString:@"SDL3Cocoa_WindowListener"] ||
                    ![listener respondsToSelector:@selector(windowDidBecomeKey:)]) return event;
                [listener windowDidBecomeKey:[NSNotification
                    notificationWithName:NSWindowDidBecomeKeyNotification object:target]];
                if (getSDLFocus() != receiver) return event;
            }
        }
        if (event.type != NSEventTypeFlagsChanged) {
            priorModifiers = getSDLModifiers();
            // SDL3 SDL_Keymod values; use only receiver-local state. Cua's
            // KeyUp retains the same flags. Restore after this event's Cocoa
            // dispatch, including nested event reads in text interpretation.
            uint16_t mods = priorModifiers & ~((uint16_t)0x0fc3);
            if (event.modifierFlags & NSEventModifierFlagShift) mods |= 0x0001;
            if (event.modifierFlags & NSEventModifierFlagControl) mods |= 0x0040;
            if (event.modifierFlags & NSEventModifierFlagOption) mods |= 0x0100;
            if (event.modifierFlags & NSEventModifierFlagCommand) mods |= 0x0400;
            setSDLModifiers(mods);
            restoreModifiers = YES;
            modifiedKeyEvent = event;
        }
        if (trace) {
            NSData *data = [NSJSONSerialization dataWithJSONObject:@{
                @"action": @"key_received", @"type": @(event.type),
                @"key_code": @(event.keyCode), @"window_id": @(event.windowNumber),
                @"modifiers": @(event.modifierFlags),
                @"app_active": @([NSApp isActive]), @"target_key": @(target.isKeyWindow)
            } options:0 error:nil];
            if (data) { fwrite(data.bytes, 1, data.length, trace); fputc('\n', trace); fflush(trace); }
        }
        return event;
    }
}

static void logEntry(NSString *action, NSEvent *event) {
    if (!trace) return;
    NSDictionary *entry = @{
        @"action": action, @"type": @(event.type),
        @"window_id": @(event.windowNumber),
        @"x": @(event.locationInWindow.x), @"y": @(event.locationInWindow.y),
        @"virtual_buttons": @(atomic_load(&virtualButtons))
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:entry options:0 error:nil];
    if (data) { fwrite(data.bytes, 1, data.length, trace); fputc('\n', trace); fflush(trace); }
}

static NSUInteger combinedPressedButtons(id cls, SEL selector) {
    return originalPressedButtons(cls, selector) | atomic_load(&virtualButtons);
}

__attribute__((constructor)) static void installIngress(void) {
    const char *pidText = getenv("PHONE_AGENT_CUA_SOURCE_PID");
    const char *titleText = getenv("PHONE_AGENT_CUA_WINDOW_TITLE");
    const char *targetExecutable = getenv("PHONE_AGENT_CUA_TARGET_EXECUTABLE");
    if (!pidText || !titleText || !targetExecutable) return;
    char executable[PATH_MAX], actual[PATH_MAX], expected[PATH_MAX];
    uint32_t length = sizeof(executable);
    if (_NSGetExecutablePath(executable, &length) != 0 ||
        !realpath(executable, actual) || !realpath(targetExecutable, expected) ||
        strcmp(actual, expected) != 0) return;
    driverPID = (pid_t)strtol(pidText, NULL, 10);
    if (driverPID <= 0) return;
    targetTitle = [NSString stringWithUTF8String:titleText];
    const char *tracePath = getenv("PHONE_AGENT_CUA_INGRESS_LOG");
    if (tracePath) trace = fopen(tracePath, "a");
    const char *manualPath = getenv("PHONE_AGENT_CUA_MANUAL_INPUT_LOG");
    manualTrace = manualPath && (!tracePath || strcmp(manualPath, tracePath) != 0) ?
        fopen(manualPath, "a") : trace;
    if (trace) {
        fprintf(trace, "{\"action\":\"loaded\",\"pid\":%d}\n", getpid());
        fflush(trace);
    }
    dispatch_async(dispatch_get_main_queue(), ^{
        setSDLFocus = dlsym(RTLD_DEFAULT, "SDL_SetKeyboardFocus");
        getSDLFocus = dlsym(RTLD_DEFAULT, "SDL_GetKeyboardFocus_REAL");
        if (!getSDLFocus) getSDLFocus = dlsym(RTLD_DEFAULT, "SDL_GetKeyboardFocus");
        getSDLModifiers = dlsym(RTLD_DEFAULT, "SDL_GetModState_REAL");
        if (!getSDLModifiers) getSDLModifiers = dlsym(RTLD_DEFAULT, "SDL_GetModState");
        setSDLModifiers = dlsym(RTLD_DEFAULT, "SDL_SetModState_REAL");
        if (!setSDLModifiers) setSDLModifiers = dlsym(RTLD_DEFAULT, "SDL_SetModState");
        Method next = class_getInstanceMethod([NSApp class],
            @selector(nextEventMatchingMask:untilDate:inMode:dequeue:));
        originalNextEvent = (void *)method_getImplementation(next);
        method_setImplementation(next, (IMP)nextReceivedEvent);
        Method send = class_getInstanceMethod([NSApp class], @selector(sendEvent:));
        originalSendEvent = (void *)method_getImplementation(send);
        method_setImplementation(send, (IMP)dispatchReceivedEvent);
        Method method = class_getClassMethod([NSEvent class], @selector(pressedMouseButtons));
        originalPressedButtons = (void *)method_getImplementation(method);
        method_setImplementation(method, (IMP)combinedPressedButtons);
        NSEventMask mask = NSEventMaskLeftMouseDown | NSEventMaskLeftMouseUp | NSEventMaskLeftMouseDragged;
        monitor = [NSEvent addLocalMonitorForEventsMatchingMask:mask handler:^NSEvent *(NSEvent *event) {
            CGEventRef cg = event.CGEvent;
            if (!cg || CGEventGetIntegerValueField(cg, kCGEventSourceUnixProcessID) != driverPID ||
                ![event.window.title isEqualToString:targetTitle]) return event;
            NSString *identity = [NSString stringWithFormat:@"%llu:%lu:%ld:%ld:%g:%g",
                (unsigned long long)CGEventGetTimestamp(cg), (unsigned long)event.type,
                (long)event.windowNumber, (long)event.clickCount,
                event.locationInWindow.x, event.locationInWindow.y];
            if ([identity isEqualToString:lastIdentity]) {
                logEntry(@"duplicate_dropped", event);
                return nil;
            }
            lastIdentity = identity;
            if (event.type == NSEventTypeLeftMouseDown) atomic_fetch_or(&virtualButtons, 1);
            if (event.type == NSEventTypeLeftMouseUp) atomic_fetch_and(&virtualButtons, ~((NSUInteger)1));
            if (event.type == NSEventTypeLeftMouseDown || event.type == NSEventTypeLeftMouseUp) {
                // Seed the receiver's own mouse cache from the received event.
                NSEvent *motion = [NSEvent mouseEventWithType:NSEventTypeMouseMoved
                    location:event.locationInWindow modifierFlags:event.modifierFlags
                    timestamp:event.timestamp windowNumber:event.windowNumber context:nil
                    eventNumber:event.eventNumber clickCount:0 pressure:0];
                [event.window sendEvent:motion];
            }
            logEntry(@"accepted", event);
            return event;
        }];
        if (manualTrace) {
            fprintf(manualTrace, "{\"action\":\"input_observer_ready\",\"source\":\"mirror_manual\","
                "\"monotonic_ns\":%llu,\"pid\":%d,\"evidence_only\":true,"
                "\"keyboard_receiver_available\":%s}\n", (unsigned long long)monotonicNS(), getpid(),
                getSDLFocus ? "true" : "false");
            fflush(manualTrace);
            captureManualInitialState();
        }
        if (trace) {
            NSData *ready = [NSJSONSerialization dataWithJSONObject:@{
                @"action": @"ready", @"source_pid": @(driverPID),
                @"window_title": targetTitle, @"adapter_version": @2,
                @"keyboard_focus_method": setSDLFocus ? @"sdl_export" : @"cocoa_listener",
                @"keyboard_receiver_available": @(getSDLFocus && getSDLModifiers && setSDLModifiers)
            } options:0 error:nil];
            if (ready) { fwrite(ready.bytes, 1, ready.length, trace); fputc('\n', trace); fflush(trace); }
        }
    });
}
