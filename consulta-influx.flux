from(bucket: "sensores")
    |> range(start: -10m)
    |> group(columns: ["_measurement", "machine", "_field"])
    |> last()