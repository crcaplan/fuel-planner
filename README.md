# Fuel Planner

A nutrition planner for cycling, running and triathlon. It runs on this Mac only.

    cd ~/fuel-planner
    uv run fuel-planner

Then open http://127.0.0.1:5050. (Set `PORT` to use another port.)

- Your data is in `data/fuel.db`. Copy the `data` folder to back it up.
- Run the tests with `uv run pytest`.
- The fueling rules and their tunable numbers are at the top of `src/fuel_planner/engine.py`.

## Pantry

Each flavor has its own count, in things you'd grab: one gel, one packet. **Import an order** reads the item list from
a Feed email, finds each product on The Feed, and uses the site's own data for nutrition and for what each multipack
contains. Gear is left out. Anything that can't be established is flagged for you, and stays out of plans until fixed.

This depends on how The Feed's pages are built today. If they change, `parse_page` in `src/fuel_planner/feed.py` is the
place to look; products can always be entered by hand.

New here? **Load a demo pantry** fills an empty pantry with sample products, which you can remove in one click. The
products are in `src/fuel_planner/demo_pantry.json`.

## Sodium estimate

Without a sweat test, a short questionnaire estimates sweat sodium. The questions follow the
[sodium chart](https://www.featherstonenutrition.com/sodium/) by sports dietitian Meghann Featherstun, who isn't
affiliated with this project. The scoring is this app's own: see `src/fuel_planner/sweat.py`.

## Outside services

Open-Meteo gets the place you type or a rounded route start (about 1 km) and the date. The Feed gets requests for its
product list and the pages of products you import or look up. Nothing about you or your order is sent.
