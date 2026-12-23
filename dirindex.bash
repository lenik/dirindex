# bash completion for dirindex and dirindex-update

_dirindex()
{
	local cur prev words cword
	_init_completion || return

	local cmds="update locate du dust duc ncdu gdu baobab gui info config version"
	local global_opts="-c --config -f --db-file -d --root-dir --auto --noauto --progress -v --verbose -q --quiet -h --help --version"

	# Find the subcommand if already given
	local cmd="" i=1
	while [[ $i -lt $cword ]]; do
		case "${words[i]}" in
			-c|--config|-f|--db-file|-d|--root-dir)
				((i += 2))
				continue
				;;
			-*)
				((i++))
				continue
				;;
			*)
				cmd="${words[i]}"
				break
				;;
		esac
	done

	case "$prev" in
		-c|--config|-f|--db-file|-o|--output|--output-file)
			_filedir
			return
			;;
		-d|--root-dir|--prune|-P|--prefix|--dir|--remove-root)
			_filedir -d
			return
			;;
		--graph-style)
			COMPREPLY=($(compgen -W 'hash half-block eighth-block' -- "$cur"))
			return
			;;
		--time-style)
			COMPREPLY=($(compgen -W 'full-iso long-iso iso' -- "$cur"))
			return
			;;
		--chart)
			COMPREPLY=($(compgen -W 'rings treemap' -- "$cur"))
			return
			;;
		-t|--type)
			if [[ "$cmd" == "locate" ]]; then
				COMPREPLY=($(compgen -W 'f d l' -- "$cur"))
				return
			fi
			;;
	esac

	if [[ -z "$cmd" ]]; then
		if [[ $cur == -* ]]; then
			COMPREPLY=($(compgen -W "$global_opts" -- "$cur"))
		else
			COMPREPLY=($(compgen -W "$cmds" -- "$cur"))
		fi
		return
	fi

	if [[ $cur == -* ]]; then
		case "$cmd" in
			update)
				COMPREPLY=($(compgen -W '-c --config -f --db-file -d --root-dir -o --output -U --database-root -x --one-file-system --exclude --exclude-caches --prune --no-default-prunes --no-prunefs --no-prune-bind-mounts --no-exclude-removable -m --fast --mtime-skip --check-files --full -j --jobs --remove-root --vacuum --progress -v --verbose -q --quiet -h --help --version' -- "$cur"))
				;;
			config)
				COMPREPLY=($(compgen -W '-c --config -d --root-dir --init -f --force --json -h --help' -- "$cur"))
				;;
			locate)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto -b --basename -w --wholename -i --ignore-case -c --count -l --limit -0 --null -r --regexp --regex -e --existing -t --type -L --long --si -P --prefix --dir -h --help' -- "$cur"))
				;;
			du)
				COMPREPLY=($(compgen -W '-f --db-file --root-dir --auto --noauto -a --all -s --summarize -d --max-depth -h --human-readable --si -b --bytes -k -m -B --block-size --apparent-size -c --total --time --time-style --files --count -S --separate-dirs -t --threshold -0 --null --sort --help' -- "$cur"))
				;;
			dust)
				COMPREPLY=($(compgen -W '--db-file --root-dir --auto --noauto -d --depth -n --number-of-lines -p --full-paths -s --apparent-size -r --reverse -c --no-colors -C --force-colors --dim -b --no-percent-bars -B --bars-on-right -z --min-size -R --screen-reader --skip-total -f --filecount -i --ignore-hidden -e --filter -v --invert-filter -t --file-types -D --only-dir -F --only-file -w --terminal-width -o --output-format -j --output-json -m --filetime -h --help' -- "$cur"))
				;;
			duc)
				COMPREPLY=($(compgen -W 'index info ls xml json graph ui gui help -h --help' -- "$cur"))
				;;
			ncdu)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto --si --apparent-size -e --extended --show-itemcount --show-mtime --show-percent --hide-graph --graph-style --sort --hide-hidden --group-directories-first --color -o --output -n --non-interactive -h --help' -- "$cur"))
				;;
			gdu)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto -a --show-apparent-size -B --show-relative-size -C --show-item-count -M --show-mtime --si -H --no-hidden -c --no-color -n --non-interactive -s --summarize --no-prefix -o --output-file -h --help' -- "$cur"))
				;;
			baobab)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto -a --apparent-size --si --chart -h --help' -- "$cur"))
				;;
			gui)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto -a --apparent-size --si --chart -l --levels --dark -h --help' -- "$cur"))
				;;
			info)
				COMPREPLY=($(compgen -W '-f --db-file -d --root-dir --auto --noauto --json --si -b --bytes -h --help' -- "$cur"))
				;;
		esac
		return
	fi

	case "$cmd" in
		update|du|dust|duc|ncdu|gdu|baobab|gui)
			_filedir -d
			;;
	esac
}

_dirindex_update()
{
	local cur prev words cword
	_init_completion || return

	if [[ $cur == -* ]]; then
		COMPREPLY=($(compgen -W '-c --config -f --db-file -d --root-dir -x --one-file-system --exclude --prune --no-default-prunes -m --fast --mtime-skip --check-files --full -j --jobs --remove-root --vacuum --progress -v --verbose -q --quiet -h --help --version' -- "$cur"))
		return
	fi
	_filedir -d
}

complete -F _dirindex dirindex
complete -F _dirindex_update dirindex-update
