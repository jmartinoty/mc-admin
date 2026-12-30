#!/bin/sh
# Essai complet dans un conteneur jetable et sans réseau : sauvegarde, puis
# déchiffrement, extraction et comparaison avec la source. N'envoie rien et
# n'affiche aucun contenu, seulement des noms et des comptes.
#
#   docker run --rm --network none --read-only --tmpfs /tmp:size=128m \
#     --cap-drop ALL --cap-add DAC_READ_SEARCH -v <data>:/source:ro \
#     --entrypoint sh mc-admin-data-backup:essai -s < essai.sh
set -eu
umask 077
export STATE=/tmp/state REMOTE=/tmp/remote RECIPIENTS=/tmp/pub ALERTMANAGER_URL='' ONCE=1
mkdir -p "$STATE" "$REMOTE" /tmp/out /tmp/vide
age-keygen -o /tmp/key 2>/dev/null
age-keygen -y /tmp/key >"$RECIPIENTS"

/app/run.sh
set -- "$REMOTE"/*.age
[ "$#" = 1 ] || { echo "KO : $# archives"; exit 1; }
if grep -qa 'users' "$1"; then echo "KO : contenu lisible"; exit 1; fi
age -d -i /tmp/key "$1" | tar xzpf - --no-same-owner -C /tmp/out

ok=0 ko=0
cd /source
find . -type f | sort >/tmp/list
while read -r f; do
	case "$f" in
	./sessions.json | *.lock)
		[ ! -e "/tmp/out/data/$f" ] || { echo "KO : $f ne devrait pas y être"; ko=$((ko + 1)); } ;;
	./*.db)
		for t in $(sqlite3 -readonly "$f" "select name from sqlite_master where type='table'"); do
			a=$(sqlite3 -readonly "$f" "select count(*) from \"$t\"")
			b=$(sqlite3 "/tmp/out/data/$f" "select count(*) from \"$t\"")
			echo "$f $t : $a lignes, $b restaurées"
			[ "$a" = "$b" ] || ko=$((ko + 1))
		done ;;
	*)
		if cmp -s "$f" "/tmp/out/data/$f" &&
			[ "$(stat -c %a "$f")" = "$(stat -c %a "/tmp/out/data/$f")" ]; then
			ok=$((ok + 1))
		else
			echo "KO : $f diffère"; ko=$((ko + 1))
		fi ;;
	esac
done </tmp/list
echo "fichiers identiques, droits compris : $ok ; écarts : $ko"

# Les pannes doivent être signalées, jamais prises pour un succès.
before=$(cat "$STATE/last_success")
if SOURCE=/tmp/vide /app/run.sh; then echo "KO : source vide acceptée"; ko=$((ko + 1)); fi
if REMOTE=/proc/interdit /app/run.sh; then echo "KO : envoi impossible accepté"; ko=$((ko + 1)); fi
mkdir -p /tmp/abime
echo x >/tmp/abime/users.json
echo x >/tmp/abime/passwords.json
echo "pas une base" >/tmp/abime/players.db
if SOURCE=/tmp/abime /app/run.sh; then echo "KO : base abîmée acceptée"; ko=$((ko + 1)); fi
[ "$(cat "$STATE/status")" = failed ] && [ "$(cat "$STATE/last_success")" = "$before" ] || ko=$((ko + 1))
[ "$ko" = 0 ] && echo "ESSAI REUSSI" || { echo "ESSAI RATE"; exit 1; }
