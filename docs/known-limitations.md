# Known limitations

- **Occupancy is a habit, not a calendar.** The plan prices people by the share
  of days each hour of the day has been occupied, so the usual evening is
  expected and the usual bedtime stops it. It takes about a week to settle, an
  hour nobody has seen falls back to the room as it is now, and a one-off visit,
  a holiday or a guest is priced as the ordinary week [D114].
- **The first morning of a room's occupancy source over-cools slightly.** The
  figure starts from a guess (1.0 hPa/h) and is first priced on the morning the
  room has been seen both occupied and empty; until the filter corrects the guess
  the plan expects moisture that may not be there. In the whole-loop simulation
  that was 24 minutes below the band, all between 08:00 and 09:00 of day one,
  with the following days inside [D113].
- **A room with no presence sensor has no occupancy source.** Such a room counts
  as occupied for ever, so people's vapour cannot be told apart from the steady
  indoor source; the term is held back and the steady source carries it, as
  before [D113].
- **A cool-to-dry change is priced as a compressor stop; dry to cool is not.**
  The house's Intesis units stop the compressor on a cool-to-dry change, and the
  plan charges the moisture the wet coil returns [D103][D116]. The export to
  24 November showed no such stop on a dry-to-cool change, so that direction is
  charged as a start only. A unit that stopped in both directions would leave
  that rebound unpriced.

- **Dry is asked no harder than the curve goes.** The unit's effort is asked across 0.5 to 4 °C of reading against setpoint, so dry is commanded at most at an effort of 4 — 2.4 °C/h on its starting curve, more as the curve learns up. The office's trial of 14 November used an effort of 6-7 (a setpoint of 18 against a reading of 28) and took the room down 2.56 °C/h; the component cannot ask that hard, and cools instead.
- **Dry's curve starts from a guess.** It begins at 0.4 °C/h a step (0.4 at the floor, 2.4 at the top) and is learned only from minutes the unit actually ran dry. A room whose plan never chooses dry keeps that guess, so a unit whose dry is weaker or stronger than the office's of 14 November 2026 reads wrong until dry is run [D109].
- **One sensor per room, in the room.** The room's air is taken as well mixed and read by one sensor where people are. A sensor in the air conditioner's airflow reads the unit, not the room.
- **The model needs weeks to settle.** It forecasts well within days, but its separate figures (how much the walls hold, what the sun adds) need weeks of varied weather to pull apart. Until then the forecast is right but the figures may trade against each other.
- **The forecast matters.** The plan looks six hours ahead on the weather forecast. A poor forecast means a poorer plan; the PID still holds the room.
- **Cloud at the windows** is taken from the forecast's cloud cover or UV index for the hour.
- **Irregular use** of a room (people and appliances at odd hours) shows up as forecast error, because the model learns a daily pattern.
- **Without a compressor frequency sensor, a meter or `hvac_action`,** off or fan-only is taken as not running, and in any other mode the compressor's starts and stops are read from rises and falls in the house load. Another appliance switching at the same moment can be taken for the compressor, and two units started within a few minutes of each other cannot be told apart. A meter on the unit's own circuit removes both problems: it measures that compressor and nothing else [D110].
- **Another automation writing to the same air conditioners** is overridden every cycle. The command log in diagnostics shows it.
- **A sensor that stops changing** while Home Assistant still shows it as available is trusted.
- **Ducted systems** with one indoor unit and zone dampers cannot be driven: the component controls one unit per room.
- **One window direction per room.** A corner room with two glazed walls is treated as one direction.
- **Overhangs** are taken as wide enough that the sun cannot get round their ends.
- **Seeding needs history.** A new room is seeded from what the recorder keeps, 10 days unless you changed it.
- **The demand forecast** reaches the next tariff change only when it is within six hours, because that is how far the plans look. Beyond that, it says so.
- **The learned controller** can be fitted and loaded per room, but it only
  proposes: the plan and PID are in charge until the arbiter hands over on
  evidence, and no fitted policy has won. Four policies fitted on the
  simulated room held it in band 34–41% of days they were not trained on,
  against the plan's 100%, so they stay out. Three learnt to rest always,
  because data gathered under the plan only contains states the plan keeps
  the room in, where resting is cheapest; the fourth learnt to hold the band
  by running a hundred starts a day. A proper outcome-based trainer — episodes
  the policy explores, and a validation set — is what is missing. None is
  supplied with the integration.
