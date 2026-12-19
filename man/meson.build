man_cmd = [
    asciidoctor,
    '-b', 'manpage',
    '-a', 'project-version=' + meson.project_version(),
    '-a', 'project-year=@0@'.format(project_year),
    '-a', 'project-author=' + project_author,
    '-a', 'project-email=' + project_email,
    '-o', '@OUTPUT@',
    '@INPUT@',
]

custom_target(
    'dirindex-man',
    input: 'dirindex.adoc',
    output: 'dirindex.1',
    command: man_cmd,
    build_by_default: true,
    install: true,
    install_dir: mandir / 'man1',
)

foreach loc : ['ar', 'de', 'es', 'fr', 'it', 'ja', 'ko', 'zh_CN']
    subdir(loc)
endforeach
