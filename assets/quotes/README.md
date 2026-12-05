# Quote style assets

Used by `utils/quote_styles.py` and `utils/quote_animated.py` (the styles of `/image text quote` and the Quote Message menu).

| File | What | Source | License |
|---|---|---|---|
| `polaroid.jpg` | An instant photo on a wooden table, cropped and scaled down | Photo by Rirri on Unsplash: https://unsplash.com/photos/white-and-blue-picture-on-brown-wooden-surface-fdogTkCRHG4 | Unsplash License |
| `stagetalk.webp` | A speaker on stage: a wide shot cut to a close-up, cropped to 640x360 at 12 fps | Two videos by Max Medyk on Pexels: https://www.pexels.com/video/engaging-business-presentation-by-a-speaker-34917491/ and https://www.pexels.com/video/engaging-business-conference-speaker-presentation-34917507/ | Pexels License |
| `stagetalk.json` | Where the speaker's face is in each frame of `stagetalk.webp`, and the frame where the shot cuts | Made by `scripts/build_stagetalk_asset.py` from the two videos | |

The polaroid's photo and writing areas are the `POLAROID_PHOTO` and `POLAROID_STRIP` corners in `utils/quote_styles.py`: change them if the picture is replaced.
