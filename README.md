# Suivi Conso

**Dashboard web local et autonome de suivi personnel de consommation.**

Suivi Conso fonctionne entièrement hors ligne, avec une interface web servie localement et une base de données **SQLite**. Aucune dépendance externe n'est requise : la bibliothèque standard de Python suffit. L'application est également empaquetée en `.deb` pour une intégration directe au bureau Linux.

---

## Fonctionnalités

* **Indicateurs clés (KPI)** : jours écoulés depuis la dernière entrée, record personnel de sobriété, mois le plus élevé, quantités ventilées par produit et dépenses de la période (avec cumul et moyenne mensuelle).
* **Saisie rapide & complète** : date/heure, type de produit (avec suggestions automatiques), quantité (supporte des unités personnalisées), coût en €, déclencheur/contexte et note libre, plus un bouton **« Reprendre la dernière »**.
* **Visualisations interactives (SVG)** :
  * Graphique d'évolution (par jour, par mois, Top mois) en quantité (barres empilées par produit) ou en dépenses, avec **moyenne mobile** (7j / 30j) et repères week-ends.
  * Calendrier annuel façon *heatmap* sur les 12 derniers mois.
  * Répartition par déclencheurs ou par produits (triable par quantité, nombre d'entrées ou dépenses).
  * *Heatmap* des créneaux à risque (**Jour × Heure**).
  * Graphique **Semaine type** (total ou moyenne par jour) et matrice croisée **Déclencheur × Produit**.
* **Bilan mensuel & Journal avancé** : tableau mensuel triable avec variations (%) et coûts moyens en infobulle ; journal avec **recherche instantanée**, tri par colonne, pagination, édition via modale et annulation (*Undo*) après suppression.
* **Filtres croisés** : filtre global par période (`7j`, `30j`, `90j`, `12m`, `Tout`), par mois, par produit et par déclencheur — tous cliquables directement depuis les puces, légendes et tableaux.
* **Mode Discret & Thèmes** : bouton **Discret** pour remplacer les noms de produits par des alias neutres et flouter les notes au repos ; thème sombre et thème clair mémorisés.
* **Mode Exemple isolé** : chargement/suppression de données de démonstration sans jamais affecter tes données personnelles (`is_demo`).
* **Sauvegardes & Exports** :
  * Export **CSV** (entrées filtrées, bilan mensuel, envies évitées) et **JSON**.
  * Import **JSON** avec choix entre **fusion** (doublons exacts ignorés) ou **remplacement**.
  * **Backup SQLite à chaud** (`.db`) via l'API native `sqlite3.backup()`.
* **Persistance de l'interface** : thème, mode discret, filtres, métriques, modes d'affichage et tri du journal conservés dans `localStorage`.
