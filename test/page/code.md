Each recording has a file, `mix-ci.toml`, that lists what Mix CI builds. This one is the concert's, whole:

```
[concert.clip]
mix = [{ sequence = "RECORD", region = "The first aria of the evening", from = 30, to = 60 }]

[concert.song]
mix = [{ sequence = "RECORD", region = "The first aria of the evening" }]

[concert.full]
mix = [
  { sequence = "RECORD", region = "The first aria of the evening" },
  { sequence = "RECORD", region = "The second aria – with a longer name than the first" },
]
deliver = ["Arias"]
```

The clip is the thirty seconds checked first, the song is one whole piece, and full is the whole round.

The steps can no longer be set anywhere else, and the code that guessed them is deleted. If the file is missing, or names a piece that is not in the project, the run stops and says so.

Nothing was mixed to check this. The planned mixes of every project were compared before and after, and only the two that were wrong have changed. The others plan the same mixes as they did before.
