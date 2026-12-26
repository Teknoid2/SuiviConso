# Suivi Conso

Un **dashboard web local et autonome** pour suivre sa consommation personnelle de drogue, visualiser ses habitudes et garder le contrôle sur ses données — sans aucune dépendance externe.

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/Base-SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Offline](https://img.shields.io/badge/100%25-Local%20%26%20Hors%20ligne-10b981?style=flat-square)
![Debian](https://img.shields.io/badge/Paquet-.deb-A81D33?style=flat-square&logo=debian&logoColor=white)

---

![Image](https://i.ibb.co/zHQNNncY/image-de-Bkz1.webp) 


## En bref

**Suivi Conso** tourne entièrement sur ta machine : une interface web légère servie en local, un unique fichier **SQLite** pour tout stocker, et zéro bibliothèque tierce à installer.

Il peut être installé comme une application de bureau sous Debian / Ubuntu grâce au paquet `.deb` ou lancer directement via l'AppImage.

---

## Fonctionnalités

### Tableau de bord & suivi quotidien

* **Indicateurs clés (KPI)**
  Jours écoulés depuis la dernière entrée, record personnel de sobriété, mois le plus élevé, quantités par produit et dépenses de la période (avec cumul et moyenne mensuelle).

* **Saisie rapide**
  Date/heure, produit (avec suggestions automatiques), quantité (unités personnalisables), coût en €, déclencheur et note libre — avec un bouton **« Reprendre la dernière »**.

* **Filtres croisés dynamiques**
  Filtrage global par période (`7j`, `30j`, `90j`, `12m`, `Tout`), par mois, par produit ou par déclencheur, directement depuis les puces, légendes et tableaux.

---

### Visualisations interactives (SVG)

* **Courbe d'évolution** — vue par jour, par mois ou *Top mois*, en quantités (barres empilées par produit) ou en dépenses, avec **moyenne mobile** (7j / 30j) et repères week-ends.

* **Calendrier annuel** — vue *heatmap* sur les 12 derniers mois.

* **Déclencheurs & produits** — répartition triable par quantité, nombre d'entrées ou dépenses.

* **Créneaux à risque** — *heatmap* **Jour × Heure** pour repérer les moments récurrents.

* **Semaine type & matrice croisée** — moyenne/total du lundi au dimanche et corrélation **Déclencheur × Produit**.

---

### Journal & bilan mensuel

* **Bilan mensuel** — tableau triable avec évolution en `%` et coûts moyens affichés au survol.

* **Journal avancé** — recherche instantanée, tri par colonne, pagination, modification via modale et annulation (**Undo**) après suppression.

* **Mode Exemple isolé** — charge et efface des données de démonstration sans toucher aux vraies entrées (`is_demo`).

---

### Confort, confidentialité & sauvegardes

* **Mode Discret** — remplace les noms de produits par des alias neutres et floute les notes au repos.

* **Thèmes & persistance** — thème clair/sombre, filtres, métriques, modes d'affichage et tri sauvegardés automatiquement dans le navigateur (`localStorage`).

* **Exports & imports** — export **CSV** (entrées filtrées, bilan mensuel, envies évitées) et **JSON**, plus import **JSON** (fusion sans doublons exacts ou remplacement complet).

* **Backup SQLite à chaud** — téléchargement d'une copie propre (`.db`) via `sqlite3.backup()`.

---

## Confidentialité & sécurité locale

* **Aucune donnée envoyée** — pas de télémétrie, pas de serveur distant, aucune police ou librairie externe.
* **Accès local uniquement** — le serveur écoute exclusivement sur `127.0.0.1`.
* **Protection de l'API** — validation des en-têtes `Host`, `Origin` et `Sec-Fetch-Site` contre les requêtes cross-origin / DNS rebinding.
* **Portabilité totale** — toutes les données tiennent dans un seul fichier `.db` facile à sauvegarder ou déplacer.

---

## Licence

MIT (ou à adapter selon ton choix).
