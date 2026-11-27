/* Independent SDL diagnostic surface; receives events and controls no device.
 * Public API: SDL3/SDL_events.h and SDL3/SDL_mouse.h (installed SDL headers).
 */
#include <SDL3/SDL.h>
#include <inttypes.h>
#include <stdio.h>
#include <unistd.h>

static void json_string(FILE *out, const char *text) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)(text ? text : ""); *p; ++p) {
        switch (*p) {
            case '"': fputs("\\\"", out); break;
            case '\\': fputs("\\\\", out); break;
            case '\b': fputs("\\b", out); break;
            case '\f': fputs("\\f", out); break;
            case '\n': fputs("\\n", out); break;
            case '\r': fputs("\\r", out); break;
            case '\t': fputs("\\t", out); break;
            default:
                if (*p < 0x20) fprintf(out, "\\u%04x", (unsigned)*p);
                else fputc(*p, out);
        }
    }
    fputc('"', out);
}

static Uint32 keyboard_focus(void) {
    SDL_Window *focus = SDL_GetKeyboardFocus();
    return focus ? SDL_GetWindowID(focus) : 0;
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    FILE *out = fopen(argv[1], "w");
    if (!out) return 2;
    setvbuf(out, NULL, _IOLBF, 0);
    SDL_SetHint(SDL_HINT_MOUSE_FOCUS_CLICKTHROUGH, "1");
    SDL_SetHint(SDL_HINT_VIDEO_MINIMIZE_ON_FOCUS_LOSS, "0");
    if (!SDL_Init(SDL_INIT_VIDEO)) { fprintf(stderr, "%s\n", SDL_GetError()); return 1; }
    SDL_Window *window = SDL_CreateWindow("Phone Agent Driver Probe", 420, 360, SDL_WINDOW_BORDERLESS);
    if (!window) { fprintf(stderr, "%s\n", SDL_GetError()); return 1; }
    SDL_Renderer *renderer = SDL_CreateRenderer(window, NULL);
    if (!renderer) { fprintf(stderr, "%s\n", SDL_GetError()); return 1; }
    bool text_started = SDL_StartTextInput(window);
    fprintf(out, "{\"event\":\"keyboard_state\",\"window_id\":%u,\"keyboard_focus\":%u,\"text_input_started\":%s}\n",
        SDL_GetWindowID(window), keyboard_focus(), text_started ? "true" : "false");
    fprintf(out, "{\"event\":\"ready\",\"pid\":%d,\"sdl_version\":%d,\"window_title\":\"Phone Agent Driver Probe\"}\n", getpid(), SDL_GetVersion());
    Uint64 deadline = SDL_GetTicks() + 60000;
    bool running = true;
    while (running && SDL_GetTicks() < deadline) {
        SDL_Event event;
        while (SDL_PollEvent(&event)) {
            float mx, my;
            Uint32 state = SDL_GetMouseState(&mx, &my);
            if (event.type == SDL_EVENT_MOUSE_BUTTON_DOWN || event.type == SDL_EVENT_MOUSE_BUTTON_UP) {
                fprintf(out, "{\"event\":\"%s\",\"x\":%g,\"y\":%g,\"mouse_state\":%u,\"cached_x\":%g,\"cached_y\":%g,\"which\":%u,\"received_at_ms\":%" PRIu64 "}\n",
                    event.type == SDL_EVENT_MOUSE_BUTTON_DOWN ? "down" : "up",
                    event.button.x, event.button.y, state, mx, my, event.button.which, SDL_GetTicks());
            } else if (event.type == SDL_EVENT_MOUSE_MOTION) {
                fprintf(out, "{\"event\":\"moved\",\"x\":%g,\"y\":%g,\"event_state\":%u,\"mouse_state\":%u}\n",
                    event.motion.x, event.motion.y, event.motion.state, state);
            } else if (event.type == SDL_EVENT_KEY_DOWN || event.type == SDL_EVENT_KEY_UP) {
                fprintf(out, "{\"event\":\"%s\",\"window_id\":%u,\"keyboard_focus\":%u,\"keycode\":%" PRIu32 ",\"scancode\":%d,\"modifiers\":%u,\"current_modifiers\":%u,\"repeat\":%s,\"sdl_timestamp\":%" PRIu64 "}\n",
                    event.type == SDL_EVENT_KEY_DOWN ? "keydown" : "keyup", event.key.windowID,
                    keyboard_focus(), (Uint32)event.key.key, (int)event.key.scancode,
                    (unsigned)event.key.mod, (unsigned)SDL_GetModState(), event.key.repeat ? "true" : "false", event.key.timestamp);
            } else if (event.type == SDL_EVENT_TEXT_INPUT) {
                fprintf(out, "{\"event\":\"text_input\",\"window_id\":%u,\"keyboard_focus\":%u,\"text\":",
                    event.text.windowID, keyboard_focus());
                json_string(out, event.text.text);
                fprintf(out, ",\"sdl_timestamp\":%" PRIu64 "}\n", event.text.timestamp);
            } else if (event.type == SDL_EVENT_WINDOW_FOCUS_GAINED || event.type == SDL_EVENT_WINDOW_FOCUS_LOST) {
                fprintf(out, "{\"event\":\"%s\",\"window_id\":%u,\"keyboard_focus\":%u}\n",
                    event.type == SDL_EVENT_WINDOW_FOCUS_GAINED ? "focus_gained" : "focus_lost",
                    event.window.windowID, keyboard_focus());
            } else if (event.type == SDL_EVENT_QUIT) {
                running = false;
            }
        }
        SDL_SetRenderDrawColor(renderer, 245, 245, 245, 255);
        SDL_RenderClear(renderer);
        SDL_SetRenderDrawColor(renderer, 20, 100, 220, 255);
        SDL_FRect target = {70, 70, 100, 100};
        SDL_RenderRect(renderer, &target);
        SDL_RenderPresent(renderer);
        SDL_Delay(10);
    }
    SDL_StopTextInput(window);
    SDL_DestroyRenderer(renderer);
    SDL_DestroyWindow(window);
    SDL_Quit();
    fclose(out);
    return 0;
}
