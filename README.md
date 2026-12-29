# Fuel Planner

A nutrition planner for cycling, running and triathlon. It runs on this Mac only.

    cd ~/fuel-planner
    uv run fuel-planner

Then open http://127.0.0.1:5050. (Set `PORT` to use another port.)

- Your data is in `data/fuel.db`. Copy the `data` folder to back it up.
- Run the tests with `uv run pytest`.
- The fueling rules and their tunable numbers are at the top of `src/fuel_planner/engine.py`.

Outside services: Open-Meteo gets the place you type or a rounded route start (about 1 km) and the date.
The Feed gets a request for one product page when you press "Read the label".
