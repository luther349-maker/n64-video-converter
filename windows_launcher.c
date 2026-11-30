/* Native Windows launchers for the bundled N64 Video ROM Converter.
 *
 * Built twice: a GUI (pythonw.exe) launcher and a console (python.exe)
 * launcher. Both set up the bundled MSYS2/libdragon environment before
 * starting windows_launcher.py, so no .cmd file is needed.
 */
/* -municode defines UNICODE/_UNICODE for us. Include windows.h first so the
 * base types used by shellapi.h are available. */
#include <windows.h>
#include <shellapi.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

#define BUF (MAX_PATH * 4)

#ifdef CLI_LAUNCHER
#define PYTHON_EXE L"python.exe"
#else
#define PYTHON_EXE L"pythonw.exe"
#endif

static void append_char(wchar_t *dst, size_t cap, wchar_t ch) {
    size_t used = wcslen(dst);
    if (used + 1 < cap) {
        dst[used] = ch;
        dst[used + 1] = L'\0';
    }
}

static void append_str(wchar_t *dst, size_t cap, const wchar_t *src) {
    size_t used = wcslen(dst);
    size_t i = 0;
    while (src[i] && used + i + 1 < cap) {
        dst[used + i] = src[i];
        i++;
    }
    dst[used + i] = L'\0';
}

/* Quote an argument using the Windows CommandLineToArgvW rules. */
static void append_arg(wchar_t *dst, size_t cap, const wchar_t *arg) {
    size_t backslashes = 0;
    append_char(dst, cap, L'"');
    for (const wchar_t *p = arg;; ++p) {
        if (*p == L'\\') {
            backslashes++;
            continue;
        }
        if (*p == L'"' || *p == L'\0') {
            for (size_t i = 0; i < backslashes * 2; i++) {
                append_char(dst, cap, L'\\');
            }
            backslashes = 0;
            if (*p == L'\0') {
                break;
            }
            append_char(dst, cap, L'\\');
            append_char(dst, cap, L'"');
            continue;
        }
        for (size_t i = 0; i < backslashes; i++) {
            append_char(dst, cap, L'\\');
        }
        backslashes = 0;
        append_char(dst, cap, *p);
    }
    append_char(dst, cap, L'"');
}

static void report_error(const wchar_t *message, DWORD code) {
    wchar_t text[2048];
    swprintf(text, 2048, L"%s\n\nWindows error code: %lu", message, (unsigned long)code);
#ifdef CLI_LAUNCHER
    fwprintf(stderr, L"%s\n", text);
#else
    MessageBoxW(NULL, text, L"N64 Video ROM Converter", MB_ICONERROR | MB_OK);
#endif
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR command_line, int show) {
    (void)instance;
    (void)previous;
    (void)command_line;
    (void)show;

    wchar_t exe[BUF] = {0};
    DWORD length = GetModuleFileNameW(NULL, exe, BUF);
    if (length == 0 || length >= BUF) {
        report_error(L"Could not determine the launcher location.", GetLastError());
        return 1;
    }
    wchar_t *separator = wcsrchr(exe, L'\\');
    if (separator) {
        *separator = L'\0';
    }

    wchar_t msys[BUF] = {0};
    wchar_t python[BUF] = {0};
    wchar_t script[BUF] = {0};
    wchar_t libdragon[BUF] = {0};
    wchar_t shell[BUF] = {0};
    wchar_t path[BUF * 2] = {0};
    swprintf(msys, BUF, L"%s\\msys64", exe);
    swprintf(python, BUF, L"%s\\ucrt64\\bin\\" PYTHON_EXE, msys);
    swprintf(script, BUF, L"%s\\app\\windows_launcher.py", exe);
    swprintf(libdragon, BUF, L"%s\\libdragon", exe);
    swprintf(shell, BUF, L"%s\\usr\\bin\\bash.exe", msys);
    swprintf(path, BUF * 2,
             L"%s\\ucrt64\\bin;%s\\usr\\bin;%s\\bin", msys, msys, libdragon);
    const wchar_t *old_path = _wgetenv(L"PATH");
    if (old_path) {
        append_str(path, BUF * 2, L";");
        append_str(path, BUF * 2, old_path);
    }

    SetEnvironmentVariableW(L"PATH", path);
    SetEnvironmentVariableW(L"MSYSTEM", L"UCRT64");
    SetEnvironmentVariableW(L"SHELL", shell);
    SetEnvironmentVariableW(L"N64_INST", libdragon);
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");

    int argc = 0;
    wchar_t **argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) {
        report_error(L"Could not read the command line.", GetLastError());
        return 1;
    }

    wchar_t child[BUF * 2] = {0};
    append_arg(child, BUF * 2, python);
    append_arg(child, BUF * 2, script);
    for (int i = 1; i < argc; i++) {
        append_arg(child, BUF * 2, argv[i]);
    }
    LocalFree(argv);

    STARTUPINFOW startup = {0};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION process = {0};
    if (!CreateProcessW(NULL, child, NULL, NULL, TRUE, 0, NULL, NULL,
                        &startup, &process)) {
        report_error(L"Could not start the bundled Python runtime.", GetLastError());
        return 1;
    }
    CloseHandle(process.hThread);

#ifdef CLI_LAUNCHER
    WaitForSingleObject(process.hProcess, INFINITE);
    DWORD code = 0;
    GetExitCodeProcess(process.hProcess, &code);
    CloseHandle(process.hProcess);
    return (int)code;
#else
    CloseHandle(process.hProcess);
    return 0;
#endif
}
