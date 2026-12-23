# Version is injected by packaging/rpm/Makefile via `zfr version`.
# RPM Version cannot contain '-'; use `zfr version -r` (hyphens → '_').
# srcversion is the unsanitized Meson/git version and names the tarball.
%{!?version:%global version 0.0.0}
%{!?srcversion:%global srcversion %{version}}

Name:           dirindex
Version:        %{version}
Release:        1%{?dist}
Summary:        Directory indexer with SQLite trigram search and instant disk usage tools

License:        AGPL-3.0-or-later
URL:            https://github.com/lenik/dirindex
Packager:       Lenik (谢继雷) <dirindex@bodz.net>
Source0:        %{name}-%{srcversion}.tar.xz

BuildRequires:  gcc
BuildRequires:  meson
BuildRequires:  ninja-build
BuildRequires:  python3
BuildRequires:  gettext
BuildRequires:  asciidoctor

Requires:       python3

%description
dirindex indexes specified directories into a SQLite database with an FTS5
trigram index for fast filename search (similar to plocate) and precomputed
recursive directory statistics (disk usage, apparent size, file count, and
deep mtime). It provides incremental mtime-based updates via dirindex-update
and index-backed locate, du, ncdu, gdu, baobab, and info commands.

%prep
%setup -q -n %{name}-%{srcversion}

%build
meson setup build \
    --prefix=%{_prefix} \
    --bindir=%{_bindir} \
    --datadir=%{_datadir} \
    --mandir=%{_mandir} \
    --sysconfdir=%{_sysconfdir} \
    --localstatedir=%{_localstatedir} \
    --buildtype=plain
meson compile -C build

%install
meson install -C build --destdir=%{buildroot}
chmod 4755 %{buildroot}%{_bindir}/dirindex-update
mkdir -p %{buildroot}%{_localstatedir}/log/dirindex

%files
%{_bindir}/dirindex
%{_bindir}/dirindex-locate
%{_bindir}/dirindex-update
%{_datadir}/dirindex/
%{_datadir}/bash-completion/completions/dirindex
%{_mandir}/man1/dirindex.1*
%{_mandir}/*/man1/dirindex.1*
%{_datadir}/doc/%{name}/
%{_datadir}/locale/*/LC_MESSAGES/dirindex.mo
%config(noreplace) %{_sysconfdir}/dirindex.conf
%{_sysconfdir}/cron.daily/dirindex
%{_prefix}/lib/systemd/system/dirindex-update.service
%{_prefix}/lib/systemd/system/dirindex-update.timer
%dir %{_localstatedir}/log/dirindex

%changelog
* Sat Dec 19 2026 Lenik (谢继雷) <dirindex@bodz.net>
- Implement SQLite FTS5 trigram indexer, setuid dirindex-update, and locate/du/ncdu/gdu/baobab/info commands.
* Thu Aug 20 2026 Lenik <dirindex@bodz.net>
- Align spec with debian/control (Meson, AGPL-3.0-or-later).
- Version comes from `zfr version`, the same method meson.build uses.
