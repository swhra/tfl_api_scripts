# TfL API scripts

A small set of scripts for mapping London's public transport network using TfL's public APIs.

## Files

*tfl_build.py*: Download the network graph from TfL APIs and write it to a CBOR file.
E.g. `python tfl_build.py [--output tfl.cbor]`

*tfl_reachability.py*: Load a pre-built CBOR network (`tfl.cbor` by default) and computes every reachable station from a starting point, writing a flat CSV with the best route to each reachable station.
E.g. `python tfl_reachability.py --from "<station|lat,lon>" [--input tfl.cbor] [--output tfl_reachability.csv]`

*tfl_bioptimise.py*: Load a pre-built CBOR network and finds optimal meeting points for two starting locations. Supports objectives: `total`, `avg` (amounts to same as `total`; I was sleep-deprived), and `minimax`.
E.g. `python tfl_bioptimise.py -a "<station|lat,lon>" -b "<station|lat,lon>" [--input tfl.cbor] [--objective minimax] [--output tfl_bioptimise.csv]`

## Output formats

Both reachability and bi-optimisation outputs are CSV files containing:
- `name`, `lat`, `lon` – station metadata.
- `seconds`, `time_a`, `time_b` — total travel times.
- `route`, `route_a`, `route_b` — compact, slightly graph-db-esque route format with station IDs and cleaned names. E.g. `ride:piccadilly:HUBPAD[Paddington]->HUBBDS[Bond Street](114s)`.

## Warnings

- The bioptimisation and reachability scripts assume you already have a *built* network CBOR file (`tfl.cbor`). Run `python tfl_build.py` to generate one.

