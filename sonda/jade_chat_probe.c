/*
 * Project Jade MMO - sonda de chat (somente leitura).
 *
 * Entra no processo do jogo via LD_PRELOAD ou injecao e le, da memoria do
 * cliente, o historico que o proprio jogo ja mantem em PlayerChat:
 *
 *   PlayerChat.history        Queue<string>  (ate 100 linhas)
 *   PlayerChat.HistoryText    string formatada (fallback)
 *   PlayerChat.Version        contador de versao
 *
 * Nada e alterado e nada e enviado ao servidor. A sonda grava:
 *
 *   ~/.jade-chat/messages.jsonl   uma mensagem por linha (JSON)
 *   ~/.jade-chat/status.json      estado da sonda (para a pagina)
 *   ~/.jade-chat/probe.log        log opcional (JADE_CHAT_DEBUG=1)
 *
 * Build:
 *   gcc -shared -fPIC -O2 -Wall -Wextra -pthread -o jade_chat_probe.so \
 *       jade_chat_probe.c -ldl
 */

#ifndef _WIN32
#define _GNU_SOURCE
#include <dlfcn.h>
#include <pthread.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#else
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <process.h>
#endif
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef _WIN32
#define GETPID() ((int)_getpid())
#define SLEEP_S(n) Sleep((DWORD)((n) * 1000))
#define SLEEP_MS(n) Sleep((DWORD)(n))
#else
#define GETPID() ((int)getpid())
#define SLEEP_S(n) sleep((unsigned)(n))
#define SLEEP_MS(n) usleep((useconds_t)((n) * 1000))
#endif

#if defined(_MSC_VER)
#define MSABI
#else
#define MSABI __attribute__((ms_abi))
#endif

typedef void Il2CppDomain;
typedef void Il2CppAssembly;
typedef void Il2CppImage;
typedef void Il2CppClass;
typedef void Il2CppField;
typedef void Il2CppObject;
typedef void Il2CppArray;
typedef struct { void *klass; void *monitor; } Il2CppObjectHeader;
typedef struct { Il2CppObjectHeader obj; void *bounds; size_t max_length; } Il2CppArrayHeader;
typedef struct { Il2CppObjectHeader obj; } Il2CppObjectDef;
typedef struct { Il2CppObjectDef obj; int32_t length; uint16_t chars[1]; } Il2CppString;

static Il2CppDomain* (*il2cpp_domain_get)(void) MSABI;
static Il2CppAssembly* (*il2cpp_domain_assembly_open)(Il2CppDomain*, const char*) MSABI;
static Il2CppImage* (*il2cpp_assembly_get_image)(Il2CppAssembly*) MSABI;
static Il2CppClass* (*il2cpp_class_from_name)(Il2CppImage*, const char*, const char*) MSABI;
static Il2CppField* (*il2cpp_class_get_field_from_name)(Il2CppClass*, const char*) MSABI;
static void (*il2cpp_field_static_get_value)(Il2CppField*, void*) MSABI;
static size_t (*il2cpp_field_get_offset)(Il2CppField*) MSABI;
static Il2CppClass* (*il2cpp_object_get_class)(Il2CppObject*) MSABI;
static size_t (*il2cpp_array_length)(Il2CppArray*) MSABI;
static size_t (*il2cpp_class_array_element_size)(Il2CppClass*) MSABI;
static const char* (*il2cpp_class_get_name)(Il2CppClass*) MSABI;
static Il2CppClass* (*il2cpp_class_get_parent)(Il2CppClass*) MSABI;

static bool g_loaded = false;
static bool g_debug = false;
static bool g_started = false;
static long g_poll_ms = 200;
static long g_start_delay = 12;
static char g_msg_path[512] = "";
static char g_status_path[512] = "";
static char g_log_path[512] = "";
static uint64_t g_last_diag_ms = 0;

/* ------------------------------------------------------------------ */
/* utilidades                                                          */
/* ------------------------------------------------------------------ */

static uint64_t now_ms(void) {
#ifdef _WIN32
    static LARGE_INTEGER freq = {0};
    if (!freq.QuadPart) QueryPerformanceFrequency(&freq);
    LARGE_INTEGER c; QueryPerformanceCounter(&c);
    return (uint64_t)(c.QuadPart * 1000 / freq.QuadPart);
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
#endif
}

static uint64_t epoch_ms(void) {
#ifdef _WIN32
    FILETIME ft;
    GetSystemTimeAsFileTime(&ft);
    uint64_t v = ((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime;
    return v / 10000ULL - 11644473600000ULL;
#else
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
#endif
}

static uint64_t name_hash(const char *s) {
    uint64_t h = 1469598103934665603ULL; /* FNV-1a */
    while (s && *s) { h ^= (unsigned char)*s++; h *= 1099511628211ULL; }
    return h;
}

static long env_long(const char *name, long def, long lo, long hi) {
    const char *v = getenv(name);
    if (!v || !*v) return def;
    long n = strtol(v, NULL, 10);
    if (n < lo) n = lo;
    if (n > hi) n = hi;
    return n;
}

static bool env_bool(const char *name, bool def) {
    const char *v = getenv(name);
    if (!v || !*v) return def;
    if (!strcmp(v, "0") || !strcmp(v, "false") || !strcmp(v, "no")) return false;
    if (!strcmp(v, "1") || !strcmp(v, "true") || !strcmp(v, "yes")) return true;
    return def;
}

static void slog(const char *fmt, ...) {
    if (!g_debug || !g_log_path[0]) return;
    static unsigned log_writes = 0;
    if ((++log_writes & 511u) == 0) {
        struct stat sb;
        if (stat(g_log_path, &sb) == 0 && sb.st_size > 4 * 1024 * 1024) {
            char bak[600];
            snprintf(bak, sizeof(bak), "%s.1", g_log_path);
            rename(g_log_path, bak);
        }
    }
    FILE *f = fopen(g_log_path, "a");
    if (!f) return;
    va_list ap; va_start(ap, fmt);
    fprintf(f, "%llu ", (unsigned long long)now_ms());
    vfprintf(f, fmt, ap);
    fputc('\n', f);
    va_end(ap);
    fclose(f);
}

static void diag(const char *fmt, ...) {
    uint64_t t = now_ms();
    if (t - g_last_diag_ms < 3000) return;
    g_last_diag_ms = t;
    char buf[1024];
    va_list ap; va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    slog("%s", buf);
}

/* So o processo do jogo interessa. /proc/self/comm tem no maximo 15 chars. */
static bool is_game_process(void) {
#ifndef _WIN32
    char comm[256] = {0};
    FILE *f = fopen("/proc/self/comm", "r");
    if (!f) return true;
    if (fgets(comm, sizeof(comm), f)) {
        char *nl = strchr(comm, '\n');
        if (nl) *nl = 0;
    }
    fclose(f);
    return strstr(comm, "Project Jade") != NULL;
#else
    return true;
#endif
}

/* ------------------------------------------------------------------ */
/* IL2CPP: exports do PE GameAssembly.dll                              */
/* ------------------------------------------------------------------ */

static uintptr_t g_pe_base = 0;

static char *next_token(char **cursor) {
    char *s = *cursor;
    while (*s == ' ' || *s == '\t' || *s == '\n' || *s == '\r') s++;
    if (!*s) { *cursor = s; return NULL; }
    char *start = s;
    while (*s && *s != ' ' && *s != '\t' && *s != '\n' && *s != '\r') s++;
    if (*s) *s++ = 0;
    *cursor = s;
    return start;
}

static bool find_pe_base(void) {
    if (g_pe_base) return true;
#ifdef _WIN32
    HMODULE h = GetModuleHandleW(L"GameAssembly.dll");
    if (!h) h = GetModuleHandleA("GameAssembly.dll");
    if (!h) return false;
    g_pe_base = (uintptr_t)h;
#else
    FILE *f = fopen("/proc/self/maps", "r");
    if (!f) return false;
    char line[512];
    while (fgets(line, sizeof(line), f)) {
        if (!strstr(line, "GameAssembly.dll")) continue;
        char *cur = line;
        char *range = next_token(&cur);
        char *perms = next_token(&cur);
        char *offstr = next_token(&cur);
        if (!range || !perms || !offstr) continue;
        unsigned long start = strtoul(range, NULL, 16);
        unsigned long offset = strtoul(offstr, NULL, 16);
        if (start && offset == 0) { g_pe_base = (uintptr_t)start; break; }
    }
    fclose(f);
    if (!g_pe_base) return false;
#endif
    slog("il2cpp: GameAssembly.dll em 0x%llx", (unsigned long long)g_pe_base);
    return true;
}

static void* pe_export(const char *name) {
    if (!g_pe_base) return NULL;
    uint8_t *b = (uint8_t*)g_pe_base;
    if (b[0] != 'M' || b[1] != 'Z') return NULL;
    int32_t lfanew = *(int32_t*)(b + 0x3C);
    if (lfanew <= 0 || lfanew > 0x100000) return NULL;
    uint8_t *pe = b + lfanew;
    if (memcmp(pe, "PE\0\0", 4) != 0) return NULL;
    uint8_t *opt = pe + 4 + 20;
    if (*(uint16_t*)opt != 0x20B) return NULL;
    uint32_t exp_rva = *(uint32_t*)(opt + 112);
    if (!exp_rva) return NULL;
    uint8_t *exp = b + exp_rva;
    uint32_t num_funcs = *(uint32_t*)(exp + 20);
    uint32_t num_names = *(uint32_t*)(exp + 24);
    uint32_t funcs_rva = *(uint32_t*)(exp + 28);
    uint32_t names_rva = *(uint32_t*)(exp + 32);
    uint32_t ords_rva = *(uint32_t*)(exp + 36);
    if (!num_funcs || !num_names || num_names > 100000) return NULL;
    uint32_t *funcs = (uint32_t*)(b + funcs_rva);
    uint32_t *names = (uint32_t*)(b + names_rva);
    uint16_t *ords = (uint16_t*)(b + ords_rva);
    for (uint32_t i = 0; i < num_names; i++) {
        const char *candidate = (const char*)(b + names[i]);
        if (strcmp(candidate, name) != 0) continue;
        uint16_t ordinal = ords[i];
        if (ordinal >= num_funcs) return NULL;
        uint32_t rva = funcs[ordinal];
        if (!rva) return NULL;
        return b + rva;
    }
    return NULL;
}

static bool load_il2cpp(void) {
    if (!find_pe_base()) {
        diag("il2cpp: GameAssembly.dll ainda nao mapeada");
        return false;
    }
#define S(name) *(void**)&name = (void*)pe_export(#name)
    S(il2cpp_domain_get); S(il2cpp_domain_assembly_open); S(il2cpp_assembly_get_image);
    S(il2cpp_class_from_name); S(il2cpp_class_get_field_from_name);
    S(il2cpp_field_static_get_value); S(il2cpp_field_get_offset);
    S(il2cpp_object_get_class); S(il2cpp_array_length);
    S(il2cpp_class_array_element_size); S(il2cpp_class_get_name);
    S(il2cpp_class_get_parent);
#undef S
    g_loaded = il2cpp_domain_get && il2cpp_domain_assembly_open &&
               il2cpp_assembly_get_image && il2cpp_class_from_name &&
               il2cpp_class_get_field_from_name && il2cpp_field_get_offset &&
               il2cpp_object_get_class && il2cpp_array_length;
    if (g_loaded) slog("il2cpp: exports resolvidos");
    return g_loaded;
}

/* ------------------------------------------------------------------ */
/* leitura de campos                                                    */
/* ------------------------------------------------------------------ */

#define FCACHE_MAX 64
typedef struct {
    Il2CppClass *klass;
    uint64_t hash;
    size_t offset;   /* SIZE_MAX = campo inexistente */
} FieldCacheEntry;

static FieldCacheEntry g_fcache[FCACHE_MAX];
static int g_fcache_n = 0;

static void* get_instance_field_ptr(Il2CppObject *obj, const char *name) {
    if (!obj || !il2cpp_object_get_class) return NULL;
    Il2CppClass *klass = il2cpp_object_get_class(obj);
    if (!klass) return NULL;
    uint64_t h = name_hash(name);
    for (int i = 0; i < g_fcache_n; i++) {
        if (g_fcache[i].klass == klass && g_fcache[i].hash == h) {
            return g_fcache[i].offset == SIZE_MAX
                 ? NULL : (void*)((char*)obj + g_fcache[i].offset);
        }
    }
    size_t off = SIZE_MAX;
    Il2CppField *f = il2cpp_class_get_field_from_name(klass, name);
    if (f) {
        off = il2cpp_field_get_offset(f);
        if (off > 100000) off = SIZE_MAX;
    }
    if (g_fcache_n < FCACHE_MAX) {
        g_fcache[g_fcache_n].klass = klass;
        g_fcache[g_fcache_n].hash = h;
        g_fcache[g_fcache_n].offset = off;
        g_fcache_n++;
    }
    return off == SIZE_MAX ? NULL : (void*)((char*)obj + off);
}

static bool read_int_field(Il2CppObject *obj, const char *name, int32_t *out) {
    void *p = get_instance_field_ptr(obj, name);
    if (!p) return false;
    *out = *(int32_t*)p;
    return true;
}

static Il2CppObject* read_object_field(Il2CppObject *obj, const char *name) {
    void *p = get_instance_field_ptr(obj, name);
    if (!p) return NULL;
    return *(Il2CppObject**)p;
}

/* Alguns campos (ex.: TMP_Text.m_text) ficam numa classe base. */
static void* get_instance_field_ptr_walk(Il2CppObject *obj, const char *name) {
    if (!obj || !il2cpp_object_get_class || !il2cpp_field_get_offset) return NULL;
    Il2CppClass *klass = il2cpp_object_get_class(obj);
    for (int depth = 0; klass && depth < 24; depth++) {
        Il2CppField *f = il2cpp_class_get_field_from_name(klass, name);
        if (f) {
            size_t off = il2cpp_field_get_offset(f);
            if (off > 100000) return NULL;
            return (void*)((char*)obj + off);
        }
        klass = il2cpp_class_get_parent ? il2cpp_class_get_parent(klass) : NULL;
    }
    return NULL;
}

static Il2CppObject* find_behaviour(Il2CppObject *network_identity, const char *class_name);

static Il2CppClass *g_nc_class = NULL;
static Il2CppClass *g_sm_class = NULL;
static Il2CppField *g_local_player_field = NULL;

static bool ensure_classes(Il2CppDomain *dom) {
    if (!dom) return false;
    if (!g_nc_class) {
        Il2CppAssembly *a = il2cpp_domain_assembly_open(dom, "Mirror");
        Il2CppImage *img = a ? il2cpp_assembly_get_image(a) : NULL;
        if (img) g_nc_class = il2cpp_class_from_name(img, "Mirror", "NetworkClient");
    }
    if (!g_sm_class) {
        Il2CppAssembly *a = il2cpp_domain_assembly_open(dom, "Assembly-CSharp");
        Il2CppImage *img = a ? il2cpp_assembly_get_image(a) : NULL;
        if (img) g_sm_class = il2cpp_class_from_name(img, "", "SimpleMove");
    }
    if (g_nc_class && !g_local_player_field) {
        g_local_player_field = il2cpp_class_get_field_from_name(
            g_nc_class, "<localPlayer>k__BackingField");
        if (!g_local_player_field)
            g_local_player_field = il2cpp_class_get_field_from_name(g_nc_class, "localPlayer");
    }
    return g_nc_class && g_sm_class && g_local_player_field;
}

static Il2CppObject *static_field_value(Il2CppField *f) {
    if (!f) return NULL;
    Il2CppObject *v = NULL;
    il2cpp_field_static_get_value(f, &v);
    return v;
}

static Il2CppObject* find_local_simple_move(void) {
    Il2CppObject *lp = static_field_value(g_local_player_field);
    if (!lp) return NULL;
    return find_behaviour(lp, "SimpleMove");
}

static Il2CppObject* find_behaviour(Il2CppObject *network_identity, const char *class_name) {
    if (!network_identity) return NULL;
    Il2CppObject *behaviours = read_object_field(network_identity, "<NetworkBehaviours>k__BackingField");
    if (!behaviours) behaviours = read_object_field(network_identity, "NetworkBehaviours");
    if (!behaviours || !il2cpp_array_length) return NULL;
    size_t n = il2cpp_array_length((Il2CppArray*)behaviours);
    Il2CppClass *ak = il2cpp_object_get_class(behaviours);
    size_t esz = ak && il2cpp_class_array_element_size ?
                 il2cpp_class_array_element_size(ak) : 8;
    if (n > 512 || esz == 0 || esz > 64) return NULL;
    char *base = (char*)behaviours + sizeof(Il2CppArrayHeader);
    for (size_t i = 0; i < n; i++) {
        Il2CppObject *b = *(Il2CppObject**)(base + i * esz);
        if (!b) continue;
        Il2CppClass *bk = il2cpp_object_get_class(b);
        const char *bn = bk && il2cpp_class_get_name ? il2cpp_class_get_name(bk) : NULL;
        if (bn && strcmp(bn, class_name) == 0) return b;
    }
    return NULL;
}

/* ------------------------------------------------------------------ */
/* strings UTF-16 -> UTF-8                                             */
/* ------------------------------------------------------------------ */

#define MAX_LINE 4096

static void utf16_to_utf8(const uint16_t *s, int32_t len, char *out, size_t cap) {
    size_t j = 0;
    if (!out || cap == 0) return;
    for (int32_t i = 0; i < len; i++) {
        uint32_t c = s[i];
        if (c >= 0xD800 && c <= 0xDBFF && i + 1 < len &&
            s[i + 1] >= 0xDC00 && s[i + 1] <= 0xDFFF) {
            c = 0x10000u + ((c - 0xD800u) << 10) + (s[i + 1] - 0xDC00u);
            i++;
        } else if (c >= 0xD800 && c <= 0xDFFF) {
            c = '?';
        }
        if (c == '\n' || c == '\r' || c == '\t') {
            if (j + 1 >= cap) break;
            out[j++] = (char)c;
            continue;
        }
        if (c < 0x20) c = ' ';
        if (c < 0x80) {
            if (j + 1 >= cap) break;
            out[j++] = (char)c;
        } else if (c < 0x800) {
            if (j + 2 >= cap) break;
            out[j++] = (char)(0xC0 | (c >> 6));
            out[j++] = (char)(0x80 | (c & 0x3F));
        } else if (c < 0x10000) {
            if (j + 3 >= cap) break;
            out[j++] = (char)(0xE0 | (c >> 12));
            out[j++] = (char)(0x80 | ((c >> 6) & 0x3F));
            out[j++] = (char)(0x80 | (c & 0x3F));
        } else {
            if (j + 4 >= cap) break;
            out[j++] = (char)(0xF0 | (c >> 18));
            out[j++] = (char)(0x80 | ((c >> 12) & 0x3F));
            out[j++] = (char)(0x80 | ((c >> 6) & 0x3F));
            out[j++] = (char)(0x80 | (c & 0x3F));
        }
    }
    out[j] = 0;
}

static bool string_to_utf8(Il2CppString *s, char *buf, size_t cap) {
    if (!s) return false;
    int32_t len = s->length;
    if (len < 0 || len > MAX_LINE * 2) return false;
    utf16_to_utf8(s->chars, len, buf, cap);
    return true;
}

/* Uma linha de chat nunca deve ter quebra de linha. */
static void sanitize_line(char *s) {
    for (; *s; s++) {
        if (*s == '\n' || *s == '\r' || *s == '\t') *s = ' ';
    }
}

static void trim_line(char *s) {
    char *p = s;
    while (*p == ' ') p++;
    if (p != s) memmove(s, p, strlen(p) + 1);
    size_t n = strlen(s);
    while (n && s[n - 1] == ' ') s[--n] = 0;
}

static void json_escape(const char *in, char *out, size_t cap) {
    size_t j = 0;
    unsigned char c;
    if (!out || cap == 0) return;
    while ((c = (unsigned char)*in++) != 0) {
        if (c == '"' || c == '\\') {
            if (j + 2 >= cap) break;
            out[j++] = '\\';
            out[j++] = (char)c;
        } else if (c == '\n') {
            if (j + 2 >= cap) break;
            out[j++] = '\\'; out[j++] = 'n';
        } else if (c == '\r') {
            if (j + 2 >= cap) break;
            out[j++] = '\\'; out[j++] = 'r';
        } else if (c == '\t') {
            if (j + 2 >= cap) break;
            out[j++] = '\\'; out[j++] = 't';
        } else if (c < 0x20) {
            if (j + 6 >= cap) break;
            snprintf(out + j, 7, "\\u%04x", c);
            j += 6;
        } else {
            if (j + 1 >= cap) break;
            out[j++] = (char)c;
        }
    }
    out[j] = 0;
}

/* ------------------------------------------------------------------ */
/* snapshot do historico                                               */
/* ------------------------------------------------------------------ */

#define MAX_LINES 256

typedef struct {
    char *v[MAX_LINES];
    int n;
} Snapshot;

static void snapshot_free(Snapshot *s) {
    if (!s) return;
    for (int i = 0; i < s->n; i++) free(s->v[i]);
    s->n = 0;
}

static bool snapshot_add(Snapshot *s, const char *line) {
    if (!s || s->n >= MAX_LINES) return false;
    trim_line((char*)line);
    if (!line[0]) return false;
    size_t len = strlen(line);
    if (len > MAX_LINE - 1) len = MAX_LINE - 1; /* nunca gera JSON truncado */
    char *copy = (char*)malloc(len + 1);
    if (!copy) return false;
    memcpy(copy, line, len);
    copy[len] = 0;
    s->v[s->n++] = copy;
    return true;
}

/* Le Queue<string> (campos _array/_head/_size) do PlayerChat.
 * Cada item e um ponteiro de string. */
static bool read_history_queue(Il2CppObject *pc, Snapshot *out) {
    Il2CppObject *q = read_object_field(pc, "history");
    if (!q || !il2cpp_array_length) return false;
    void *pa = get_instance_field_ptr(q, "_array");
    if (!pa) return false;
    Il2CppArray *arr = *(Il2CppArray**)pa;
    if (!arr) return false;
    int32_t head = 0, size = 0;
    if (!read_int_field(q, "_head", &head)) return false;
    if (!read_int_field(q, "_size", &size)) return false;
    size_t arrlen = il2cpp_array_length(arr);
    if (size < 0 || size > MAX_LINES || arrlen == 0 || arrlen > 4096) return false;
    if ((size_t)size > arrlen) return false;
    if (head < 0 || (size_t)head >= arrlen) head = 0;
    char *base = (char*)arr + sizeof(Il2CppArrayHeader);
    for (int32_t i = 0; i < size; i++) {
        size_t idx = ((size_t)head + (size_t)i) % arrlen;
        Il2CppString *str = *(Il2CppString**)(base + idx * 8);
        if (!str) continue;
        char buf[MAX_LINE];
        if (!string_to_utf8(str, buf, sizeof(buf))) continue;
        sanitize_line(buf);
        snapshot_add(out, buf);
    }
    return true;
}

/* Ultimo fallback: o texto do TMP_Text que a UI usa para exibir o chat.
 * Le JadeClientUI.Instance.chatHistory.m_text. */
static Il2CppClass *g_ui_class = NULL;
static Il2CppField *g_ui_instance_field = NULL;

static bool read_ui_chat_text(Il2CppDomain *dom, Snapshot *out) {
    if (!dom) return false;
    if (!g_ui_class) {
        Il2CppAssembly *a = il2cpp_domain_assembly_open(dom, "Assembly-CSharp");
        Il2CppImage *img = a ? il2cpp_assembly_get_image(a) : NULL;
        if (img) g_ui_class = il2cpp_class_from_name(img, "", "JadeClientUI");
    }
    if (g_ui_class && !g_ui_instance_field) {
        g_ui_instance_field = il2cpp_class_get_field_from_name(
            g_ui_class, "<Instance>k__BackingField");
        if (!g_ui_instance_field)
            g_ui_instance_field = il2cpp_class_get_field_from_name(g_ui_class, "Instance");
    }
    if (!g_ui_instance_field) return false;
    Il2CppObject *ui = static_field_value(g_ui_instance_field);
    if (!ui) return false;
    Il2CppObject *tmp = read_object_field(ui, "chatHistory");
    if (!tmp) return false;
    void *p = get_instance_field_ptr_walk(tmp, "m_text");
    if (!p) p = get_instance_field_ptr_walk(tmp, "m_Text");
    if (!p) return false;
    Il2CppString *txt = *(Il2CppString**)p;
    if (!txt) return false;
    int32_t len = txt->length;
    if (len <= 0 || len > 200000) return false;
    size_t cap = (size_t)len * 4 + 1;
    char *buf = (char*)malloc(cap);
    if (!buf) return false;
    utf16_to_utf8(txt->chars, len, buf, cap);
    char *line = buf;
    while (line && *line && out->n < MAX_LINES) {
        char *nl = strchr(line, '\n');
        if (nl) *nl = 0;
        char *cr = strchr(line, '\r');
        if (cr) *cr = 0;
        trim_line(line);
        if (*line) snapshot_add(out, line);
        line = nl ? nl + 1 : NULL;
    }
    free(buf);
    return out->n > 0;
}

/* Fallback: HistoryText e a string formatada que a UI do jogo exibe. */
static bool read_history_text(Il2CppObject *pc, Snapshot *out) {
    Il2CppString *txt = read_object_field(pc, "<HistoryText>k__BackingField");
    if (!txt) return false;
    int32_t len = txt->length;
    if (len <= 0 || len > 200000) return false;
    size_t cap = (size_t)len * 4 + 1;
    char *buf = (char*)malloc(cap);
    if (!buf) return false;
    utf16_to_utf8(txt->chars, len, buf, cap);
    char *p = buf;
    while (p && *p && out->n < MAX_LINES) {
        char *nl = strchr(p, '\n');
        if (nl) *nl = 0;
        char *cr = strchr(p, '\r');
        if (cr) *cr = 0;
        char *line = p;
        trim_line(line);
        if (*line) snapshot_add(out, line);
        p = nl ? nl + 1 : NULL;
    }
    free(buf);
    return out->n > 0;
}

/* ------------------------------------------------------------------ */
/* publicacao                                                          */
/* ------------------------------------------------------------------ */

static int g_session = 0;
static char g_player_name[128] = "";
static Snapshot g_prev;
static bool g_have_prev = false;

static void rotate_messages(void) {
    if (!g_msg_path[0]) return;
    struct stat sb;
    if (stat(g_msg_path, &sb) == 0 && sb.st_size > 8 * 1024 * 1024) {
        char bak[600];
        snprintf(bak, sizeof(bak), "%s.1", g_msg_path);
        rename(g_msg_path, bak);
    }
}

static void emit_object(const char *json_line) {
    if (!g_msg_path[0]) return;
    rotate_messages();
    FILE *f = fopen(g_msg_path, "a");
    if (!f) return;
    fputs(json_line, f);
    fputc('\n', f);
    fclose(f);
}

static void emit_message(const char *text, int hist) {
    char *esc = (char*)malloc((size_t)MAX_LINE * 7 + 16);
    if (!esc) return;
    json_escape(text, esc, (size_t)MAX_LINE * 7 + 16);
    char line[32768];
    snprintf(line, sizeof(line),
             "{\"t\":%llu,\"s\":%d,\"h\":%d,\"text\":\"%s\"}",
             (unsigned long long)epoch_ms(), g_session, hist ? 1 : 0, esc);
    free(esc);
    emit_object(line);
}

static void emit_session(const char *player) {
    char esc[512];
    json_escape(player ? player : "", esc, sizeof(esc));
    char line[1024];
    snprintf(line, sizeof(line),
             "{\"t\":%llu,\"s\":%d,\"type\":\"session\",\"player\":\"%s\"}",
             (unsigned long long)epoch_ms(), g_session, esc);
    emit_object(line);
    slog("sessao %d iniciada (personagem=%s)", g_session, player && *player ? player : "?");
}

static void write_status(bool ok, int version, int lines) {
    if (!g_status_path[0]) return;
    char esc_name[512];
    json_escape(g_player_name, esc_name, sizeof(esc_name));
    char tmp[600];
    snprintf(tmp, sizeof(tmp), "%s.tmp", g_status_path);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    fprintf(f,
        "{\"ok\":%s,\"fresh\":%s,\"updated\":%llu,\"version\":%d,"
        "\"lines\":%d,\"player\":\"%s\",\"probe\":\"jade-chat\"}\n",
        ok ? "true" : "false", ok ? "true" : "false",
        (unsigned long long)epoch_ms(), version, lines, esc_name);
    fclose(f);
    rename(tmp, g_status_path);
}

/* Descobre mensagens novas comparando o snapshot atual com o anterior.
 * O historico e uma fila: novas linhas entram no fim e antigas saem do
 * inicio. Entao o sufixo do snapshot anterior casa com o prefixo do novo. */
static int process_snapshot(Snapshot *cur) {
    int added = 0;
    if (!g_have_prev) {
        for (int i = 0; i < cur->n; i++) { emit_message(cur->v[i], 1); added++; }
    } else {
        int maxk = g_prev.n < cur->n ? g_prev.n : cur->n;
        int k;
        for (k = maxk; k >= 0; k--) {
            bool same = true;
            for (int i = 0; i < k; i++) {
                if (strcmp(g_prev.v[g_prev.n - k + i], cur->v[i]) != 0) {
                    same = false;
                    break;
                }
            }
            if (same) break;
        }
        for (int i = k; i < cur->n; i++) { emit_message(cur->v[i], 0); added++; }
    }
    snapshot_free(&g_prev);
    g_prev = *cur;
    cur->n = 0;
    g_have_prev = true;
    return added;
}

/* ------------------------------------------------------------------ */
/* jogador / PlayerChat                                                */
/* ------------------------------------------------------------------ */

static Il2CppObject *g_pc = NULL;
static uint64_t g_last_pc_search = 0;

static void read_player_name(Il2CppObject *pc, char *out, size_t cap) {
    out[0] = 0;
    if (!pc) return;
    Il2CppObject *ni = read_object_field(pc, "<netIdentity>k__BackingField");
    if (!ni) ni = read_object_field(pc, "netIdentity");
    Il2CppObject *np = find_behaviour(ni, "PlayerNameplate");
    if (!np) return;
    Il2CppString *s = read_object_field(np, "displayName");
    if (!s) s = read_object_field(np, "<displayName>k__BackingField");
    if (!s) return;
    char buf[128];
    if (string_to_utf8(s, buf, sizeof(buf))) {
        sanitize_line(buf);
        trim_line(buf);
        snprintf(out, cap, "%s", buf);
    }
}

/* ------------------------------------------------------------------ */
/* worker / inicio                                                     */
/* ------------------------------------------------------------------ */

static void worker(void *arg) {
    (void)arg;
#ifndef _WIN32
    prctl(PR_SET_NAME, "jade-chat", 0, 0, 0);
#endif
    uint64_t start = now_ms();
    Il2CppObject *player = NULL;
    uint64_t last_resolve = 0;

    for (;;) {
        if (!g_loaded && !load_il2cpp()) { SLEEP_S(2); continue; }
        if (now_ms() - start < (uint64_t)g_start_delay * 1000ULL) {
            SLEEP_MS(200);
            continue;
        }

        Il2CppDomain *dom = il2cpp_domain_get();
        if (!dom || !ensure_classes(dom)) { SLEEP_S(2); continue; }

        uint64_t t = now_ms();
        if (!player || t - last_resolve >= 1000) {
            Il2CppObject *found = find_local_simple_move();
            if (found != player) {
                player = found;
                g_pc = NULL;
                snapshot_free(&g_prev);
                g_have_prev = false;
                if (player) slog("jogador local: %p", (void*)player);
                else slog("jogador local indisponivel");
            }
            last_resolve = t;
        }
        if (!player) {
            write_status(false, -1, 0);
            SLEEP_MS(500);
            continue;
        }

        if (!g_pc || t - g_last_pc_search >= 3000) {
            g_last_pc_search = t;
            Il2CppObject *pni = read_object_field(player, "<netIdentity>k__BackingField");
            if (!pni) pni = read_object_field(player, "netIdentity");
            Il2CppObject *pc = find_behaviour(pni, "PlayerChat");
            if (pc && pc != g_pc) {
                g_pc = pc;
                g_have_prev = false;
                snapshot_free(&g_prev);
                g_session = (int)(epoch_ms() & 0x7fffffff);
                read_player_name(g_pc, g_player_name, sizeof(g_player_name));
                Il2CppObject *q = read_object_field(g_pc, "history");
                Il2CppObject *ht = read_object_field(g_pc, "<HistoryText>k__BackingField");
                int32_t vv = -1;
                bool vok = read_int_field(g_pc, "<Version>k__BackingField", &vv);
                slog("PlayerChat: %p history=%p HistoryText=%p Version=%d(ok=%d) name=%s",
                     (void*)g_pc, (void*)q, (void*)ht, vv, vok ? 1 : 0,
                     g_player_name[0] ? g_player_name : "?");
                emit_session(g_player_name);
            }
        }
        if (!g_pc) {
            write_status(false, -1, 0);
            SLEEP_MS(300);
            continue;
        }

        Snapshot cur = {0};
        bool ok = read_history_queue(g_pc, &cur);
        if (!ok) ok = read_history_text(g_pc, &cur);
        if (!ok) ok = read_ui_chat_text(dom, &cur);

        int32_t version = -1;
        read_int_field(g_pc, "<Version>k__BackingField", &version);
        if (version < 0) read_int_field(g_pc, "Version", &version);

        if (ok) {
            int added = process_snapshot(&cur);
            if (added > 0) slog("+%d mensagens (total na fila=%d)", added, g_prev.n);
        } else {
            diag("historico ainda indisponivel (history/HistoryText vazios)");
            snapshot_free(&cur);
        }

        /* Atualiza o nome do personagem de vez em quando (pode trocar). */
        if (g_player_name[0] == 0) read_player_name(g_pc, g_player_name, sizeof(g_player_name));

        write_status(ok, version, g_prev.n);
        SLEEP_MS(g_poll_ms);
    }
}

#ifdef _WIN32
static DWORD WINAPI win_worker(LPVOID arg) { worker(arg); return 0; }
#endif

#ifndef _WIN32
typedef long (*NtCreateThreadExFn)(void **thread_handle, unsigned long desired_access,
                                   void *object_attributes, void *process_handle,
                                   void *start, void *arg,
                                   unsigned long flags, size_t zero_bits,
                                   size_t stack, size_t max_stack,
                                   void *attr_list);

static unsigned long __attribute__((ms_abi)) wine_worker_entry(void *arg) {
    worker(arg);
    return 0;
}

static void *open_loaded_ntdll(void) {
    FILE *f = fopen("/proc/self/maps", "r");
    if (!f) return NULL;
    char line[4096], path[4096];
    void *h = NULL;
    while (fgets(line, sizeof(line), f)) {
        if (!strstr(line, "/ntdll.so")) continue;
        char *slash = strchr(line, '/');
        if (!slash) continue;
        size_t n = strcspn(slash, "\n");
        if (n >= sizeof(path)) n = sizeof(path) - 1;
        memcpy(path, slash, n);
        path[n] = 0;
        char *del = strstr(path, " (deleted)");
        if (del) *del = 0;
        h = dlopen(path, RTLD_LAZY | RTLD_LOCAL | RTLD_NOLOAD);
        if (!h) h = dlopen(path, RTLD_LAZY | RTLD_LOCAL);
        if (h) break;
    }
    fclose(f);
    return h;
}

static NtCreateThreadExFn find_nt_create_thread_ex(void) {
    static NtCreateThreadExFn fn = NULL;
    if (fn) return fn;
    void *loaded = open_loaded_ntdll();
    if (loaded) {
        void *p = dlsym(loaded, "NtCreateThreadEx");
        if (p) return fn = (NtCreateThreadExFn)p;
    }
    static const char *paths[] = {
        "ntdll.so",
        "/usr/lib/wine/x86_64-unix/ntdll.so",
        "/usr/lib64/wine/x86_64-unix/ntdll.so",
        "/usr/local/lib/wine/x86_64-unix/ntdll.so",
    };
    for (size_t i = 0; i < sizeof(paths) / sizeof(paths[0]); i++) {
        void *h = dlopen(paths[i], RTLD_LAZY | RTLD_LOCAL);
        if (!h) continue;
        void *p = dlsym(h, "NtCreateThreadEx");
        if (p) { fn = (NtCreateThreadExFn)p; break; }
    }
    return fn;
}

static void* spawn_wine_thread(void) {
    NtCreateThreadExFn fn = find_nt_create_thread_ex();
    if (!fn) return NULL;
    void *handle = NULL;
    fn(&handle, 0, NULL, (void*)-1, (void*)wine_worker_entry, NULL,
       0, 0, 0, 0, NULL);
    return handle;
}

/* Hook de clock_gettime: cria a thread Wine na thread principal do jogo,
 * que possui TEB. Fora do processo do jogo apenas chama o original. */
static volatile int g_clock_hook_done = 0;
static volatile int g_clock_hook_busy = 0;

int clock_gettime(clockid_t clk_id, struct timespec *tp) {
    static int (*real_clock_gettime)(clockid_t, struct timespec *) = NULL;
    static volatile int resolving = 0;
    if (!real_clock_gettime && !resolving) {
        resolving = 1;
        real_clock_gettime = (int (*)(clockid_t, struct timespec *))
            dlsym(RTLD_NEXT, "clock_gettime");
        resolving = 0;
    }
    int rc = real_clock_gettime ? real_clock_gettime(clk_id, tp) : -1;
    if (!g_clock_hook_done && !g_started && !g_clock_hook_busy &&
        (long)syscall(SYS_gettid) == (long)GETPID() && is_game_process()) {
        g_clock_hook_busy = 1;
        void *handle = spawn_wine_thread();
        if (handle) { g_clock_hook_done = 1; g_started = 1; }
        g_clock_hook_busy = 0;
    }
    return rc;
}
#endif

/* ------------------------------------------------------------------ */
/* caminhos e entradas                                                 */
/* ------------------------------------------------------------------ */

static void mkdir_parent(const char *path) {
    char dir[512];
    snprintf(dir, sizeof(dir), "%s", path ? path : "");
    char *slash = strrchr(dir, '/');
    if (!slash) return;
    *slash = 0;
    if (!dir[0]) return;
#ifndef _WIN32
    mkdir(dir, 0755);
#else
    CreateDirectoryA(dir, NULL);
#endif
}

static void dirname_of(const char *path, const char *fallback, char *out, size_t cap) {
    const char *slash = strrchr(path ? path : "", '/');
    if (!slash) {
        snprintf(out, cap, "%s", fallback ? fallback : "");
        return;
    }
    size_t n = (size_t)(slash - path);
    if (n >= cap) n = cap - 1;
    memcpy(out, path, n);
    out[n] = 0;
}

static void init_paths(void) {
    const char *h = getenv("HOME");
    if (!h || !*h) h = "/tmp";
    char root[448];
    snprintf(root, sizeof(root), "%s/.jade-chat", h);

    if (!g_msg_path[0]) {
        const char *env = getenv("JADE_CHAT_MESSAGES");
        if (env && *env) snprintf(g_msg_path, sizeof(g_msg_path), "%s", env);
        else snprintf(g_msg_path, sizeof(g_msg_path), "%s/messages.jsonl", root);
    }
    mkdir_parent(g_msg_path);

    if (!g_status_path[0]) {
        const char *env = getenv("JADE_CHAT_STATUS");
        if (env && *env) snprintf(g_status_path, sizeof(g_status_path), "%s", env);
        else {
            char dir[448];
            dirname_of(g_msg_path, root, dir, sizeof(dir));
            snprintf(g_status_path, sizeof(g_status_path), "%s/status.json", dir);
        }
    }
    mkdir_parent(g_status_path);

    if (!g_log_path[0]) {
        const char *env = getenv("JADE_CHAT_LOG");
        if (env && *env) snprintf(g_log_path, sizeof(g_log_path), "%s", env);
        else {
            char dir[448];
            dirname_of(g_msg_path, root, dir, sizeof(dir));
            snprintf(g_log_path, sizeof(g_log_path), "%s/probe.log", dir);
        }
    }

    g_debug = env_bool("JADE_CHAT_DEBUG", false);
    g_poll_ms = env_long("JADE_CHAT_POLL_MS", 200, 50, 5000);
    g_start_delay = env_long("JADE_CHAT_START_DELAY", 12, 0, 300);
}

/* Entrada para injecao tardia (jogo ja aberto). O caminho recebido e o
 * arquivo de mensagens (mantem compatibilidade com o injetor existente). */
__attribute__((visibility("default")))
int jade_chat_start(const char *messages_path) {
    if (messages_path && *messages_path) {
        snprintf(g_msg_path, sizeof(g_msg_path), "%s", messages_path);
        g_status_path[0] = 0;
        g_log_path[0] = 0;
    }
    init_paths();
    if (!g_msg_path[0]) return 0;
    if (g_started) return 1;
    g_start_delay = 0;
#ifdef _WIN32
    HANDLE th = CreateThread(NULL, 0, win_worker, NULL, 0, NULL);
    if (th) CloseHandle(th);
#else
    if (spawn_wine_thread() == NULL) return 0;
#endif
    g_started = 1;
    return 1;
}

/* O injetar_linux do mod de bosses procura este simbolo. */
__attribute__((visibility("default")))
int jade_boss_start(const char *messages_path) { return jade_chat_start(messages_path); }

#ifdef _WIN32
BOOL APIENTRY DllMain(HMODULE hMod, DWORD reason, LPVOID reserved) {
    (void)hMod; (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(hMod);
        init_paths();
    }
    return TRUE;
}
#else
__attribute__((constructor))
static void init_linux(void) { init_paths(); }
#endif
