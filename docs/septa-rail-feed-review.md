# SEPTA Regional Rail feed review

Reviewed November 2026 using SEPTA's official API documentation
(https://api.septa.org/) and static GTFS release
[v202611010](https://github.com/septadev/GTFS/releases/tag/v202611010).
All sources used here are public; no paid service or new API key is needed.

## Sources and boundaries

- **TrainView remains the train-position source.** A comparison sample found
  33 TrainView trains versus 26 unique vehicle IDs in 44 rail GTFS-realtime
  vehicle entities. Multiple GTFS records can describe one physical train.
  Switching sources would have reduced observed coverage.
- Dedicated rail vehicle feed:
  `https://www3.septa.org/gtfsrt/septarail-pa-us/Vehicle/rtVehiclePosition.pb`
- Dedicated rail trip-update feed:
  `https://www3.septa.org/gtfsrt/septarail-pa-us/Trip/rtTripUpdates.pb`
- Dedicated rail service-alert feed:
  `https://www3.septa.org/gtfsrt/septarail-pa-us/Service/rtServiceAlerts.pb`
- In the comparison sample, all 44 vehicle trip IDs and all 52 trip-update IDs
  matched the current static rail GTFS. Six trip updates represented
  cancellations. These are snapshot counts, not promised service coverage.
  The observed train identities also matched TrainView where both were present.
- Cancellation display is **not** inferred from route membership or a train
  number parsed out of a trip ID. A future implementation must maintain an
  explicit, current static `trip_id` mapping, including service dates, before
  annotating individual trains. This review does not replace live schedules.
- Rail advisories are displayed directly from the dedicated rail alert feed.
  Route IDs are matched exactly to local route metadata. Alerts may include
  accessibility, fare, parking, and planned work information, not just delays.
  Only currently active periods are included. Feed age, missing timestamps,
  and upstream failures are exposed rather than presented as "no alerts."
- Northbound/Southbound station signage continues to use **only SEPTA Arrivals
  API direction groups**, never GTFS `direction_id`, bearings, or destinations.
- The separate bus/trolley GTFS feeds and their behavior are unchanged.

## Static data

The release retained the same 156 station IDs and 13 rail route IDs as the local
reference files. Twelve station names changed, but replacing API-facing names
would break requests: the Arrivals endpoint accepted `Claymont` and
`Conshohocken` while rejecting `Claymont Transit Center` and
`Conshohocken Station` in direct checks. Existing request names are preserved.

Two meaningful coordinate corrections were validated against current rail
GTFS stops and SEPTA's station information:

| Stop ID | Station | Latitude | Longitude |
| --- | --- | --- | --- |
| 90204 | Claymont | 39.804167 | -75.446111 |
| 90225 | Conshohocken | 40.073280 | -75.310944 |

The API applies these corrections while preserving station IDs, lines, and
legacy names. Route geometry was not replaced: a matching set of route IDs
alone does not demonstrate a shape correction.

## Staying current

Rail advisories refresh every 60 seconds; feed timestamps older than 15 minutes
are labeled stale. A failed refresh retains the last successful snapshot with
an explicit warning and retries after 60 seconds.

Check new official static releases before changing station names, train-trip
matching, or route geometry. This release's rail feed dates end November 21;
do not assume its trip mapping is valid indefinitely or treat the local
reference files as a full live timetable.

## Verification

Run `python -m unittest test_rail_alerts -v` for alert parsing, validity periods,
exact identifiers, language selection, cache failures, and freshness handling.
Check `/api/rail-alerts`, `/api/stations`, and the map after restarting.
