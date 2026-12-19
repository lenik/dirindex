project(
    'dirindex',
    'c',
    version: run_command(
        'sh',
        '-c', '''
        v=$(
            command -v zfr >/dev/null 2>&1 && zfr version 2>/dev/null || true
        )
        if [ -z "$v" ] && [ -f VERSION ]; then
            v=$(head -n1 VERSION | tr -d '\r')
            v=${v#v}
        fi
        if [ -z "$v" ]; then
            v="0.0.0" # FIXED TO 0.0.0, DO NOT MODIFY
        fi
        printf '%s' "$v"
        ''',
        check: false,
    ).stdout().strip(),
    license: 'AGPL-3.0-or-later',
    default_options: ['c_std=c11', 'warning_level=2'],
)

project_author = 'Lenik'
project_email = 'dirindex@bodz.net'
project_year = 2026

py = import('python').find_installation('python3')
fs = import('fs')
asciidoctor = find_program('asciidoctor', required: true)

prefix = get_option('prefix')
bindir = prefix / get_option('bindir')
datadir = prefix / get_option('datadir')
pkgdatadir = datadir / meson.project_name()
localedir = prefix / get_option('localedir')
mandir = prefix / get_option('mandir')
sysconfdir = get_option('sysconfdir')
systemdunitdir = prefix / 'lib' / 'systemd' / 'system'
pkgdocdir = datadir / 'doc' / meson.project_name()

# Prefer system /usr/bin/python3 for the setuid-capable C launcher so setuid
# execution never depends on a developer virtualenv path.
system_python = fs.exists('/usr/bin/python3') ? '/usr/bin/python3' : py.full_path()

subdir('po')

py_sources = files(
    'src/dirindex/__init__.py',
    'src/dirindex/__main__.py',
    'src/dirindex/baobab.py',
    'src/dirindex/cli.py',
    'src/dirindex/config.py',
    'src/dirindex/db.py',
    'src/dirindex/du.py',
    'src/dirindex/formatters.py',
    'src/dirindex/i18n.py',
    'src/dirindex/indexer.py',
    'src/dirindex/info.py',
    'src/dirindex/locate.py',
    'src/dirindex/progress.py',
    'src/dirindex/tui.py',
)

install_data(
    py_sources,
    install_dir: pkgdatadir / 'dirindex',
)

script_conf = configuration_data()
script_conf.set('BINDIR', bindir)
script_conf.set('PKGDATADIR', pkgdatadir)
script_conf.set('SRCDIR', meson.project_source_root() / 'src')
script_conf.set('VERSION', meson.project_version())

dirindex_exe = configure_file(
    input: 'src/dirindex-bin.py.in',
    output: 'dirindex',
    configuration: script_conf,
    install: true,
    install_dir: bindir,
    install_mode: 'rwxr-xr-x',
)

install_symlink(
    'dirindex-locate',
    pointing_to: 'dirindex',
    install_dir: bindir,
)

dirindex_update_entry = configure_file(
    input: 'src/dirindex-update-entry.py.in',
    output: 'dirindex-update.py',
    configuration: script_conf,
    install: true,
    install_dir: pkgdatadir,
    install_mode: 'rwxr-xr-x',
)

dirindex_update_mode = get_option('setuid') ? ['rwsr-xr-x', 'root', 'root'] : 'rwxr-xr-x'

dirindex_update_exe = executable(
    'dirindex-update',
    'src/dirindex_update.c',
    c_args: [
        '-DDIRINDEX_PYTHON_BIN="' + system_python + '"',
        '-DDIRINDEX_UPDATE_ENTRY="' + (pkgdatadir / 'dirindex-update.py') + '"',
        '-DDIRINDEX_DEV_ENTRY="' + (meson.project_build_root() / 'dirindex-update.py') + '"',
    ],
    install: true,
    install_dir: bindir,
    install_mode: dirindex_update_mode,
)

install_data(
    'dirindex.bash',
    install_dir: datadir / 'bash-completion' / 'completions',
    rename: 'dirindex',
)

install_data(
    'etc/dirindex.conf',
    install_dir: sysconfdir,
)

install_data(
    'etc/cron.daily/dirindex',
    install_dir: sysconfdir / 'cron.daily',
    install_mode: 'rwxr-xr-x',
)

install_data(
    [
        'systemd/dirindex-update.service',
        'systemd/dirindex-update.timer',
    ],
    install_dir: systemdunitdir,
)

install_data(
    [
        'LICENSE',
        'README.md',
        'README-zh_CN.md',
    ],
    install_dir: pkgdocdir,
)

custom_target(
    'dirindex-man',
    input: 'man/dirindex.adoc',
    output: 'dirindex.1',
    command: [
        asciidoctor,
        '-b', 'manpage',
        '-a', 'project-version=' + meson.project_version(),
        '-a', 'project-year=@0@'.format(project_year),
        '-a', 'project-author=' + project_author,
        '-a', 'project-email=' + project_email,
        '-o', '@OUTPUT@',
        '@INPUT@',
    ],
    build_by_default: true,
    install: true,
    install_dir: mandir / 'man1',
)

test(
    'python-unit',
    py,
    args: ['-m', 'unittest', 'discover', '-s', (meson.project_source_root() / 'tests'), '-p', 'test_*.py', '-v'],
    env: [
        'PYTHONPATH=' + (meson.project_source_root() / 'src'),
        'DIRINDEX_LOCALEDIR=' + (meson.project_build_root() / 'po'),
        'DIRINDEX_BUILD_DIR=' + meson.project_build_root(),
    ],
)

run_target(
    'posync',
    command: [
        find_program('zfr'),
        'translate',
        '--sync',
        '-C', meson.project_source_root(),
    ],
)

run_target(
    'look',
    command: [
        find_program('zfr'),
        'build',
        '--look',
        '-C', meson.project_source_root(),
        '-b', meson.project_build_root(),
    ],
)

run_target(
    'install-symlinks',
    command: [
        'bash',
        '-euc', '''
            prefix="@0@"
            bindir="@1@"
            datadir="@2@"
            mandir="@3@"
            mkdir -p "$bindir" "$datadir/bash-completion/completions" "$mandir/man1"
            sudo ln -sfn "@BUILD_ROOT@/dirindex" "$bindir/dirindex"
            sudo ln -sfn "@BUILD_ROOT@/dirindex" "$bindir/dirindex-locate"
            sudo ln -sfn "@BUILD_ROOT@/dirindex-update" "$bindir/dirindex-update"
            sudo ln -sfn "@BUILD_ROOT@/dirindex.1" "$mandir/man1/dirindex.1"
            sudo ln -sfn "@SOURCE_ROOT@/dirindex.bash" "$datadir/bash-completion/completions/dirindex"
            printf "Symlinks installed under %s\n" "$prefix"
        '''.format(get_option('prefix'), bindir, datadir, mandir),
    ],
)

run_target(
    'uninstall-symlinks',
    command: [
        'bash',
        '-euc', '''
            prefix="@0@"
            bindir="@1@"
            datadir="@2@"
            mandir="@3@"
            for p in "$bindir/dirindex" "$bindir/dirindex-locate" "$bindir/dirindex-update" "$mandir/man1/dirindex.1" "$datadir/bash-completion/completions/dirindex"
            do
                if [ -L "$p" ]; then
                    sudo rm -f "$p"
                    printf "Removed %s\n" "$p"
                else
                    printf "Skipped (not a symlink): %s\n" "$p"
                fi
            done
        '''.format(get_option('prefix'), bindir, datadir, mandir),
    ],
)
