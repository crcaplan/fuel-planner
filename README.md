# Fuel Planner

A nutrition planner for cycling, running and triathlon. It runs on this Mac only.

    cd ~/fuel-planner
    uv run fuel-planner

Then open http://localhost:5050. (Set `PORT` to use another port.)

- Your data is in `data/fuel.db`. Copy the `data` folder to back it up.
- Run the tests with `uv run pytest`.
- The fueling rules and their tunable numbers are at the top of `src/fuel_planner/engine.py`.

## Pantry

Each flavor has its own count, in things you'd grab: one gel, one packet. **Import an order** reads the item list from
a Feed email, finds each product on The Feed, and uses the site's own data for nutrition and for what each multipack
contains. Gear is left out. Anything that can't be established is flagged for you, and stays out of plans until fixed.

Bags and tubs of powder count down in scoops, and the pantry shows how many label servings are left. Plans choose the mix:
half scoops, the same in every bottle, up to the label's strength or the limit you set on the product's page. If the
scoops don't quite match what's left in the bag, correct the count in the pantry.

This depends on how The Feed's pages are built today. If they change, `parse_page` in `src/fuel_planner/feed.py` is the
place to look; products can always be entered by hand.

New here? **Load a demo pantry** fills an empty pantry with sample products, which you can remove in one click. The
products are in `src/fuel_planner/demo_pantry.json`.

Packs are counted by what's inside them. If The Feed doesn't list a pack's contents, or gives two different scoop sizes
for a bag, you're asked to check. Labels you edit yourself are never replaced by a later import.

## Recovery

Switch on **Plan my recovery too** to get targets for the first hour or two after a session. They follow general guidance
by body weight, and use recovery items from your pantry plus everyday foods. The numbers are at the top of
`src/fuel_planner/recovery.py`.

## Sodium estimate

Without a sweat test, a short questionnaire estimates sweat sodium. The questions follow the
[sodium chart](https://www.featherstonenutrition.com/sodium/) by sports dietitian Meghann Featherstun, who isn't
affiliated with this project. The scoring is this app's own: see `src/fuel_planner/sweat.py`.

## Outside services

Open-Meteo gets the place you type or a rounded route start (about 1 km) and the date. The Feed gets requests for its
product list and the pages of products you import or look up. Nothing about you or your order is sent.
