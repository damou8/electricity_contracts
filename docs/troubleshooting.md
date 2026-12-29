# Limites, dépannage et désinstallation

*[English below](#english)*

## Limites connues

- Chaque heure est partagée en deux demi-heures de même consommation. Une plage d'heures creuses qui commence à la demi-heure n'est donc suivie qu'approximativement dans cette heure.
- Les prix dynamiques (spot), les offres indexées sur le tarif réglementé et les jours spéciaux d'autres offres (Zen Flex…) ne sont pas encore pris en charge.
- Le client de l'API officielle de RTE n'a pas encore été testé sur l'API réelle.
- La page Contrats est en français ou en anglais, selon la langue de votre profil. Les nombres et les heures suivent aussi les formats de votre profil.

## Dépannage

- **La configuration réessaie sans cesse** : les tarifs ou les couleurs Tempo dont un contrat a besoin n'ont jamais pu être téléchargés. L'intégration réessaie toute seule. L'erreur figure dans les journaux.
- **La page affiche « Préparation des calculs… »** : la source se recharge, au démarrage ou après un changement de contrat. Calculer les coûts d'un nouveau contrat sur tout l'historique prend parfois quelques minutes. La page se met à jour toute seule. Si cela dure, la page de l'intégration indique l'erreur.
- **Un contrat s'arrête à une date** : les comparaisons s'arrêtent avec lui. Ses diagnostics indiquent s'il attend une couleur ou un prix.
- **Journaux de débogage** : activez-les depuis le menu de l'intégration. Ils incluent la bibliothèque `elec_tariffs`.

### Réparations

L'intégration signale ces problèmes dans **Paramètres → Réparations**. Chaque réparation disparaît toute seule quand le problème est réglé.

- **« Les couleurs Tempo ne se mettent plus à jour »** : le calendrier public de RTE échoue depuis deux jours. Ajoutez des identifiants RTE ([Configuration](configuration.md#compte-rte-facultatif)) pour que l'API officielle prenne le relais. Si l'API officielle échoue aussi, RTE est sans doute indisponible pour un moment. Les heures attendent leur couleur. Vous n'avez rien à faire.
- **« RTE refuse les identifiants »** : vérifiez l'application sur data.rte-france.com et saisissez à nouveau ses identifiants. Vous pouvez aussi vider l'ID client pour n'utiliser que le calendrier public.
- **« Les tarifs réglementés ne se mettent plus à jour »** : data.gouv.fr ne répond plus depuis deux jours. L'intégration garde les prix déjà connus. Un nouveau tarif publié entre-temps ne s'applique qu'une fois le téléchargement rétabli.
- **« *contrat* n'a pas de prix pour le … »** : aucune période de prix de ce contrat ne couvre ce jour. Ajoutez la période qui manque.
- **« *contrat* n'a pas de tarif réglementé pour le … »** : les tarifs réglementés n'ont pas de prix pour ce type de contrat à cette puissance. Vérifiez la puissance souscrite du contrat. Si elle est juste, saisissez ses prix à la main.
- **« La météo Open-Meteo ne peut pas être mise à jour »** : Open-Meteo ne répond plus depuis deux jours. L'intégration garde les heures déjà connues. Les coûts n'en dépendent pas.
- **« Le prix repère du gaz ne se met plus à jour »** : le site de la Commission de régulation de l'énergie (CRE) ne répond plus depuis deux jours. L'intégration garde les prix déjà connus. Le gaz des jours sans prix n'est compté qu'en kWh, jusqu'à ce que le téléchargement fonctionne à nouveau.

## Désinstallation

1. **Paramètres → Appareils et services → Electricity Contracts**, ouvrez le menu de l'entrée et choisissez **Supprimer**. Ses statistiques, son cache et ses réparations sont supprimés avec elle, et la page Contrats quitte le menu avec la dernière source.
2. Pour retirer aussi le code, désinstallez-la dans HACS et redémarrez Home Assistant.

---

## English

- The consumption never leaves Home Assistant. Diagnostics hide the statistic ID, the entry title (both contain the meter number), the RTE credentials and the other sensors and statistics (they are named after your rooms and devices).
- Hours are split into two half hours with the same consumption. Spot prices, offers indexed on the regulated prices and special days of other offers aren't supported yet. The official RTE API client hasn't been tested against the live API yet. The Contracts page is in French or English, following your profile's language. Numbers and times follow your profile's formats too.
- **The setup keeps retrying**: the prices or the Tempo colors a contract needs have never been downloaded. The integration retries on its own. The error is in the logs.
- **"Preparing the figures…"** on the page: the source is reloading, at startup or after a change of contract. Costing a new contract over the whole history can take a few minutes. The page updates by itself. If it lasts, the integration's page shows the error.
- **A contract stops at a date**: the comparisons stop with it. Its diagnostics tell whether it waits for a color or a price.
- **Debug logs**: turn them on from the integration's menu. They include the `elec_tariffs` library.
- **Repairs**: the integration reports these problems in **Settings → Repairs**. Each one goes away on its own once the problem is solved.
  - "Tempo colors can't be updated": RTE's public calendar has failed for two days. Add RTE credentials so that the official API takes over. If the official API fails too, RTE is probably down for a while. The hours wait for their color. You don't need to do anything.
  - "RTE refuses the credentials": check the application on data.rte-france.com and enter its credentials again. You can also clear the client ID to use only the public calendar.
  - "Regulated prices can't be updated": data.gouv.fr hasn't answered for two days. The integration keeps the prices it knows. A new price published meanwhile only applies once the download works again.
  - "*contract* has no price for …": no price period of this contract covers that day. Add the missing one.
  - "*contract* has no regulated price for …": the regulated prices have no price for this kind of contract at this power. Check the contract's subscribed power. If it is right, enter its prices by hand.
  - "Open-Meteo weather can't be updated": Open-Meteo hasn't answered for two days. The integration keeps the hours it knows. The costs don't depend on them.
  - "The gas reference price can't be updated": the website of the Commission de régulation de l'énergie (CRE) hasn't answered for two days. The integration keeps the prices it knows. The gas of days without a price is only counted in kWh until the download works again.
- **Removal**: delete the entry from **Settings → Devices & services → Electricity Contracts**. Its statistics, cache and repairs go with it, and the Contracts page leaves the sidebar with the last source. Then uninstall it in HACS and restart.
