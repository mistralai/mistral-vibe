// Default-device capture and playback over the vendored miniaudio, for audio_device.rs.
#define MINIAUDIO_IMPLEMENTATION
#define MA_NO_DECODING
#define MA_NO_ENCODING
#define MA_NO_GENERATION
#define MA_NO_RESOURCE_MANAGER
#define MA_NO_NODE_GRAPH
#define MA_NO_ENGINE
// Without a real audio system, report MA_NO_BACKEND instead of faking silent devices.
#define MA_NO_NULL
#include "miniaudio.h"

#include <stdlib.h>

#if defined(__linux__)
#include <dlfcn.h>
#include <pthread.h>

static void ignore_alsa_error(const char *file, int line, const char *function, int err, const char *fmt, ...) {
    (void)file;
    (void)line;
    (void)function;
    (void)err;
    (void)fmt;
}

static void install_alsa_error_handler(void) {
    typedef int (*set_handler)(void (*)(const char *, int, const char *, int, const char *, ...));
    void *alsa = dlopen("libasound.so.2", RTLD_NOW);
    if (alsa == NULL) {
        return;
    }
    set_handler set = (set_handler)dlsym(alsa, "snd_lib_error_set_handler");
    if (set != NULL) {
        set(ignore_alsa_error);
    }
}

// ALSA prints its errors to stderr, which would draw over the terminal UI.
static void quiet_alsa(void) {
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, install_alsa_error_handler);
}
#else
static void quiet_alsa(void) {}
#endif

const int vibe_audio_no_backend = MA_NO_BACKEND;

typedef void (*vibe_audio_proc)(void *user, ma_int16 *samples, ma_uint32 count);

typedef struct {
    ma_context context;
    ma_device device;
    vibe_audio_proc proc;
    void *user;
} vibe_audio;

static void on_data(ma_device *device, void *output, const void *input, ma_uint32 frames) {
    vibe_audio *audio = (vibe_audio *)device->pUserData;
    if (device->type == ma_device_type_capture) {
        audio->proc(audio->user, (ma_int16 *)input, frames * device->capture.channels);
    } else {
        audio->proc(audio->user, (ma_int16 *)output, frames * device->playback.channels);
    }
}

int vibe_audio_count(int capture) {
    ma_context context;
    ma_device_info *playback;
    ma_device_info *recording;
    ma_uint32 playback_count = 0;
    ma_uint32 capture_count = 0;
    quiet_alsa();
    ma_result result = ma_context_init(NULL, 0, NULL, &context);
    if (result != MA_SUCCESS) {
        return result;
    }
    result = ma_context_get_devices(&context, &playback, &playback_count, &recording, &capture_count);
    ma_context_uninit(&context);
    if (result != MA_SUCCESS) {
        return result;
    }
    return (int)(capture ? capture_count : playback_count);
}

int vibe_audio_open(int capture, ma_uint32 channels, ma_uint32 sample_rate, vibe_audio_proc proc,
                    void *user, vibe_audio **out, ma_uint32 *device_rate) {
    quiet_alsa();
    vibe_audio *audio = calloc(1, sizeof *audio);
    if (audio == NULL) {
        return MA_OUT_OF_MEMORY;
    }
    audio->proc = proc;
    audio->user = user;
    ma_device_config config = ma_device_config_init(capture ? ma_device_type_capture : ma_device_type_playback);
    if (capture) {
        config.capture.format = ma_format_s16;
        config.capture.channels = channels;
    } else {
        config.playback.format = ma_format_s16;
        config.playback.channels = channels;
    }
    config.sampleRate = sample_rate;
    config.dataCallback = on_data;
    config.pUserData = audio;
    // An own context, so a device that fails to open reports why instead of MA_NO_BACKEND.
    ma_result result = ma_context_init(NULL, 0, NULL, &audio->context);
    if (result != MA_SUCCESS) {
        free(audio);
        return result;
    }
    result = ma_device_init(&audio->context, &config, &audio->device);
    if (result != MA_SUCCESS) {
        ma_context_uninit(&audio->context);
        free(audio);
        return result;
    }
    result = ma_device_start(&audio->device);
    if (result != MA_SUCCESS) {
        ma_device_uninit(&audio->device);
        ma_context_uninit(&audio->context);
        free(audio);
        return result;
    }
    *device_rate = audio->device.sampleRate;
    *out = audio;
    return MA_SUCCESS;
}

int vibe_audio_running(vibe_audio *audio) {
    return ma_device_get_state(&audio->device) == ma_device_state_started;
}

void vibe_audio_close(vibe_audio *audio) {
    ma_device_uninit(&audio->device);
    ma_context_uninit(&audio->context);
    free(audio);
}

const char *vibe_audio_error(int result) {
    return ma_result_description((ma_result)result);
}
