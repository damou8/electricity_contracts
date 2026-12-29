# Electricity Contracts

*[English version below](#english)*

Une intégration Home Assistant qui valorise votre consommation électrique heure par heure selon plusieurs contrats français à la fois : ce que vous payez vraiment, ce qui pèse sur la facture, et ce que vous auriez payé avec une autre offre.

- **Base**, **heures pleines / heures creuses** (vos plages, à la demi-heure) et **Tempo**, aux **tarifs réglementés** avec leur historique ou à **vos propres prix** ;
- le **coût réel** suit les dates de vos contrats, sur la consommation horaire déjà dans Home Assistant (par exemple la statistique que l'[App Linky](https://github.com/bokub/ha-linky) importe depuis votre compteur Linky) ;
- tout se lit dans la page **Contrats** du menu latéral.

![La page Contrats, onglet Suivi](https://raw.githubusercontent.com/damou8/electricity_contracts/main/docs/images/overview.webp)

*Captures faites sur des données de démonstration.*

## Installation

1. Dans HACS, ouvrez le menu → **Dépôts personnalisés** et ajoutez `https://github.com/damou8/electricity_contracts` avec le type **Intégration**.
2. Installez **Electricity Contracts**, puis redémarrez Home Assistant.
3. Allez dans **Paramètres → Appareils et services → Ajouter une intégration → Electricity Contracts**.

Home Assistant 2026.10 ou plus récent. L'intégration a besoin du recorder.

Ensuite :
1. choisissez la statistique horaire de votre compteur, ou laissez vide sans compteur (prix, Tempo et chauffage seulement) ;
2. sur la page de l'intégration, **Ajouter un contrat d'électricité** pour chacun de vos contrats, passés ou à comparer, et **Ajouter un contrat de gaz** si le gaz chauffe la maison ;
3. ouvrez **Contrats** dans le menu latéral.

Le détail des champs et des options est dans [Configuration](docs/configuration.md).

## La page Contrats

Tous les utilisateurs de Home Assistant ont cette page, administrateurs ou non. Elle leur montre votre consommation et vos coûts. Seul un administrateur peut changer les contrats et les options.

Choisissez la période en haut de chaque onglet : mois, saison (septembre à août), année, 12 derniers mois ou dates.

- **Suivi** : le contrat en cours et ses prix, le prix du kWh maintenant et sur 24 h, ce que demain devrait coûter, le budget de la saison (avec les jours Tempo rouges et blancs restants), puis le coût réel, la consommation et le prix moyen de la période, mois par mois avec la température extérieure, et la part du chauffage et de l'eau chaude quand leurs statistiques électriques sont renseignées.
- **Comprendre** : journée type, heures pleines selon la couleur Tempo, consommation permanente (ce qui tourne jour et nuit), consommation selon la température, calendrier, jours les plus chers, part des heures pleines et creuses dans les kWh et les euros.
- **Chauffage** : ce que le chauffage a coûté et consommé, par jour, par radiateur et selon l'heure. Un simulateur donne le prix d'une journée selon la température dehors et dedans. Une étiquette dans le style du DPE classe le logement de A à G. L'onglet apparaît avec une température extérieure ou des statistiques de chauffage. [Comment ces chiffres sont calculés](docs/configuration.md#longlet-chauffage).
- **Comparer** : chaque contrat appliqué à votre consommation réelle, sur les mêmes heures, du moins cher au plus cher, et la facture détaillée du contrat choisi.

| Comprendre | Chauffage | Comparer | Sur mobile |
| --- | --- | --- | --- |
| ![Onglet Comprendre](https://raw.githubusercontent.com/damou8/electricity_contracts/main/docs/images/understand.webp) | ![Onglet Chauffage, avec l'étiquette DPE estimée](https://raw.githubusercontent.com/damou8/electricity_contracts/main/docs/images/heating.webp) | ![Onglet Comparer](https://raw.githubusercontent.com/damou8/electricity_contracts/main/docs/images/compare.webp) | ![Onglet Suivi sur mobile](https://raw.githubusercontent.com/damou8/electricity_contracts/main/docs/images/mobile.webp) |

Le budget de la saison et le coût de demain sont des estimations, d'après vos jours passés. Sans statistiques de chauffage, le chauffage est estimé aussi. Rien d'estimé n'est écrit dans les statistiques.

## Capteurs

L'appareil **Contrats d'électricité** a deux capteurs, pour vos automatisations :

| Capteur | Valeur |
| --- | --- |
| Prix actuel | Le prix du kWh à cet instant selon le contrat en vigueur, hors abonnement, en €/kWh. |
| Tranche actuelle | La tranche est le groupe d'heures qui a le même prix : `base`, `hp` (heures pleines) ou `hc` (heures creuses). Pour Tempo, elle a aussi la couleur du jour : `blue_hc`, `white_hp`, `red_hp`… |

Ils changent à l'heure ou à la demi-heure où la tranche change. Ils sont inconnus sans contrat en vigueur, ou si la couleur Tempo du jour n'est pas connue.

Par exemple, pour couper le chauffe-eau en heures pleines rouges :

```yaml
triggers:
  - trigger: state
    entity_id: sensor.contrats_d_electricite_tranche_actuelle
    to: red_hp
actions:
  - action: switch.turn_off
    target:
      entity_id: switch.chauffe_eau
```

## Mise à niveau depuis la 0.1

Les comparaisons, leurs capteurs et les capteurs de la source (coût réel du dernier jour, prix réel du mois, contrat actuel, dernière heure de données) sont supprimés à la mise à niveau : la page Contrats les remplace. Les statistiques restent. Dans vos automatisations, utilisez les deux capteurs ci-dessus ou l'action `electricity_contracts.compare`.

## Documentation

- [Configuration](docs/configuration.md) : source, contrats d'électricité et de gaz, leurs prix, options, compte RTE.
- [Statistiques et actions](docs/statistics.md) : statistiques écrites, tableau Énergie, graphiques, recalculs, action `compare`, mise à jour des données, historique quotidien.
- [Limites, dépannage et désinstallation](docs/troubleshooting.md).

## Confidentialité

La consommation ne quitte jamais Home Assistant. L'intégration télécharge des données publiques : les tarifs réglementés sur data.gouv.fr, le prix repère du gaz sur le site de la CRE et les couleurs Tempo chez RTE.

Elle n'envoie quelque chose que si vous activez l'une de ces deux options :
- avec la météo d'Open-Meteo, Open-Meteo reçoit la position de la maison, arrondie à environ 10 km ;
- avec l'API officielle de RTE, RTE reçoit l'ID client et le secret que vous avez saisis. Home Assistant les garde dans sa configuration.

Les diagnostics masquent le numéro du compteur, les identifiants RTE et les noms de vos capteurs et statistiques.

## Licence

[MIT](LICENSE)

---

## English

A Home Assistant integration that costs your hourly electricity consumption under several French contracts at once: what you actually pay, what weighs on the bill, and what you would have paid with another offer.

- **Base**, **peak / off-peak** (*heures pleines / heures creuses*, with your own ranges, to the half hour) and **Tempo**, at the **regulated prices** with their history or at **your own prices**;
- the **actual cost** follows your contracts' dates, on the hourly consumption already in Home Assistant (for example the statistic the [Linky app](https://github.com/bokub/ha-linky) imports from your Linky meter);
- it all shows on the **Contracts** page of the sidebar (screenshots above, in French, on demo data).

### Installation

1. In HACS, open the menu → **Custom repositories** and add `https://github.com/damou8/electricity_contracts` with the type **Integration**.
2. Install **Electricity Contracts**, then restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Electricity Contracts**.

Home Assistant 2026.10 or later. The integration needs the recorder.

Then:
1. choose the hourly statistic of your meter, or leave it empty without a meter (prices, Tempo and heating only);
2. on the integration's page, **Add an electricity contract** for each of your contracts, past ones or ones to compare, and **Add a gas contract** if gas heats the home;
3. open **Contracts** in the sidebar.

Every field and option is described in [Configuration](docs/configuration.md#english).

### The Contracts page

Every Home Assistant user has this page, administrator or not. It shows them your consumption and costs. Only an administrator can change the contracts and options.

Pick the period at the top of each tab: month, season (September to August), year, last 12 months or dates.

- **Overview**: the contract in force and its prices, the price of a kWh now and over 24 hours, what tomorrow should cost, the season budget (with the red and white Tempo days left), then the period's actual cost, consumption and average price, month by month with the outdoor temperature, and the share of heating and hot water when their electric statistics are set.
- **Understand**: typical day, peak hours by Tempo color, always-on consumption (what runs day and night), consumption against temperature, calendar, most expensive days, the share of peak and off-peak hours in the kWh and the euros.
- **Heating**: what the heating cost and used, by day, by heater and by the hour. A simulator gives the price of a day from the outdoor and indoor temperatures. A label in the style of the French DPE rates the home from A to G. The tab shows with an outdoor temperature or heating statistics. [How these figures are computed](docs/configuration.md#the-heating-tab).
- **Compare**: each contract applied to your actual consumption, over the same hours, from cheapest to dearest, and the detailed bill of the chosen one.

The season budget and tomorrow's cost are estimates, from your past days. Without heating statistics, the heating is estimated too. Nothing estimated is written to the statistics.

### Sensors

The **Electricity contracts** device has two sensors, for your automations:
- **Current price**: the price of a kWh right now under the contract in force, subscription excluded, in €/kWh;
- **Current tranche**: a tranche is the group of hours that have the same price: `base`, `hp` (peak) or `hc` (off-peak). For Tempo, it has the color of the day too: `blue_hc`, `white_hp`, `red_hp`…

They change on the hour or half hour when the tranche does. They are unknown without a contract in force, or when the day's Tempo color isn't known.

For example, to turn the water heater off during red peak hours:

```yaml
triggers:
  - trigger: state
    entity_id: sensor.electricity_contracts_current_tranche
    to: red_hp
actions:
  - action: switch.turn_off
    target:
      entity_id: switch.water_heater
```

### Upgrading from 0.1

The comparisons, their sensors and the source's sensors (actual cost of the last day, actual price this month, current contract, last hour of data) are removed by the upgrade: the Contracts page replaces them. The statistics stay. In your automations, use the two sensors above or the `electricity_contracts.compare` action.

### Documentation

- [Configuration](docs/configuration.md#english): source, electricity and gas contracts, their prices, options, RTE account.
- [Statistics and actions](docs/statistics.md#english): statistics written, Energy dashboard, charts, recomputing, `compare` action, data updates, daily history.
- [Limitations, troubleshooting and removal](docs/troubleshooting.md#english).

### Privacy

The consumption never leaves Home Assistant. The integration downloads public data: the regulated prices from data.gouv.fr, the gas reference price from the CRE's website and the Tempo colors from RTE.

It only sends something if you turn on one of these two options:
- with Open-Meteo weather, Open-Meteo gets the home's location, rounded to about 10 km;
- with RTE's official API, RTE gets the client ID and the secret you entered. Home Assistant keeps them in its configuration.

Diagnostics hide the meter number, the RTE credentials and the names of your sensors and statistics.

License: [MIT](LICENSE)
