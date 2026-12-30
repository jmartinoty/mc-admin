# Sauvegarde de l'état de mc-admin

Chaque nuit après 03h45, `/data` (comptes, historique des joueurs, journal
d'audit, réglages) est copié, chiffré avec une clé publique age, puis envoyé
dans le dossier `mc-admin-backups` de Proton Drive. Un échec lève l'alerte
`SauvegardeMcAdminEchec` et un nouvel essai a lieu 3 h plus tard.

- La base des joueurs est copiée par SQLite lui-même, puis vérifiée.
- `sessions.json` est exclu : une restauration demande de se reconnecter, et ne
  peut pas rouvrir une session révoquée.
- Rien n'est jamais supprimé dans Proton Drive (moins de 1 Mo par nuit).
- Le monde Minecraft n'est pas concerné : il a ses propres sauvegardes.

La clé est propre à mc-admin : la partie publique est dans `age_recipient.txt`, à
côté du compose ; la partie privée n'est que dans le gestionnaire de mots de
passe, jamais sur le NAS. Elle demande age 1.3 ou plus récent.

La session Proton, elle, est partagée avec My Coach et les candidatures. Ne pas
lancer deux de ces sauvegardes en même temps.

## Commandes

```sh
docker logs --tail 20 mc-admin-data-backup
docker compose exec -e ONCE=1 backup /app/run.sh
```

## Restaurer

1. Télécharger la copie voulue depuis Proton Drive sur le Mac et la déchiffrer
   avec la clé privée de mc-admin (gestionnaire de mots de passe) :

   ```sh
   umask 077
   age -d -i cle-privee.txt mc-admin-AAAAMMJJ-HHMMSS.tar.gz.age > restauration.tar.gz
   ```

2. Copier `restauration.tar.gz` dans `/Volume1/Projects/mc-admin/` sur le NAS,
   puis, dans ce dossier. L'état actuel est mis de côté, pas effacé :

   ```sh
   docker stop mc-admin
   mv data data.avant-restauration
   tar xzpf restauration.tar.gz
   docker start mc-admin
   ```

3. Se reconnecter, puis vérifier les comptes et la page Joueurs. Supprimer
   ensuite `restauration.tar.gz`, qui contient les comptes en clair.

Pour revenir en arrière : arrêter mc-admin, remettre `data.avant-restauration`
à la place de `data`, redémarrer.
