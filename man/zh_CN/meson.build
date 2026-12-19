custom_target(
    'dirindex-man-' + loc,
    input: 'dirindex.adoc',
    output: 'dirindex.1',
    command: man_cmd,
    build_by_default: true,
    install: true,
    install_dir: mandir / loc / 'man1',
)
