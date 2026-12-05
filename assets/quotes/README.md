# Quote style assets

Used by `utils/quote_styles.py` and `utils/quote_animated.py` (the styles of `/image text quote` and the Quote Message menu).

| File | What | Source | License |
|---|---|---|---|
| `cake.jpg` | A round cake in cream buttercream with dried flowers, cropped to 1200x900 | Photo by Gary Scott on Unsplash: https://unsplash.com/photos/RIOsQqBz4KQ | Unsplash License |
| `plaque.jpg` | An uninscribed carved stone memorial in St Andrew's church, Boynton, cropped to its blank tablet and scaled to 1200x900 | "Boynton, St Andrew's church, blank memorial" by Jules & Jenny, via Wikimedia Commons: https://commons.wikimedia.org/wiki/File:Boynton,_St_Andrew%27s_church,_blank_memorial_(27946815977).jpg | CC BY 2.0 (https://creativecommons.org/licenses/by/2.0/), credit required; cropped and scaled |
| `polaroid.jpg` | An instant photo on a wooden table, cropped and scaled down | Photo by Rirri on Unsplash: https://unsplash.com/photos/white-and-blue-picture-on-brown-wooden-surface-fdogTkCRHG4 | Unsplash License |
| `billboard.webp` | A drone flies toward a two-panel billboard over a highway in Lagos: 3.5 s at 12 fps, 720x405, the crop following the board | Video on Pexels: https://www.pexels.com/video/27199948/ (9 s to 12.5 s) | Pexels License |
| `billboard.json` | The billboard's corners in each frame | Made by `scripts/build_billboard_asset.py` from the video | |
| `banner.webp` | A small plane towing a letter banner across the sky: 2.8 s at 12 fps, the crop following the plane, the original banner painted over with sky | "Marriage Proposal in the Sky" by Bethany Ferr on Pexels: https://www.pexels.com/video/marriage-proposal-in-the-sky-5183205/ (7.6 s to 10.4 s) | Pexels License |
| `banner.json` | Where the plane's tail and the old banner were in each frame, the banner's slope and letter height | Made by `scripts/build_banner_asset.py` from the video | |
| `bottle.webp` | A glass bottle tumbles in on the surf, then a hand picks it up: two shots, 576x324 at 12 fps | Video by ROMAN ODINTSOV on Pexels: https://www.pexels.com/video/9185692/ (0.3 s to 4.5 s sped up, then 8 s to 10.4 s) | Pexels License |
| `bottle.jpg` | A blank card on sand beside a twig, cropped to 16:9 | Photo on Pexels: https://www.pexels.com/photo/8361428/ | Pexels License |
| `bottle.json` | The frames where the shots cut and the card's corners on `bottle.jpg` | Made by `scripts/build_bottle_asset.py` | |
| `cookie.webp` | Hands in a red silk sleeve crack a fortune cookie: 5 s sped up to 3.1 s, 800x450 at 12 fps | "A man breaking a fortune cookie" by RDNE Stock project on Pexels: https://www.pexels.com/video/a-man-breaking-a-fortune-cookie-6691559/ (4 s to 9 s) | Pexels License |
| `cookie.jpg` | A cracked fortune cookie on blue, cropped to 16:9, the printed fortune erased from its slip | Photo by Elena Koycheva on Unsplash: https://unsplash.com/photos/GUYCM0jhuSA | Unsplash License |
| `newspaper.webp` | A paperboy delivers a paper, it lands on the step, hands hold the front page up: three shots, 640x480 at 12 fps | "County on the Move" (1957-58, Bergen County Board of Chosen Freeholders), Prelinger Archives: https://archive.org/details/6162_County_on_the_Move_00_26_52_08 (0:25 to 0:38) | Public domain (US film without a copyright notice; Prelinger Archives) |
| `newspaper_hands.png`, `newspaper.json` | Masks of the hands over the page in the last shot, stacked top to bottom, and the page corners in each of its frames | Made by `scripts/build_newspaper_asset.py` from the film | |
| `stagetalk.webp` | A speaker on stage: a wide shot cut to a close-up, cropped to 640x360 at 12 fps | Two videos by Max Medyk on Pexels: https://www.pexels.com/video/engaging-business-presentation-by-a-speaker-34917491/ and https://www.pexels.com/video/engaging-business-conference-speaker-presentation-34917507/ | Pexels License |
| `stagetalk.json` | Where the speaker's face is in each frame of `stagetalk.webp`, and the frame where the shot cuts | Made by `scripts/build_stagetalk_asset.py` from the two videos | |

The real headline on the film's page is always covered by the new page. The polaroid's photo and writing areas are the `POLAROID_PHOTO` and `POLAROID_STRIP` corners in `utils/quote_styles.py`: change them if the picture is replaced.

The fortune cookie's writing areas are `COOKIE_FORTUNE` and `COOKIE_LUCKY` in `utils/quote_animated.py`. The cake's writing area is `CAKE_TOP` in `utils/quote_styles.py`. The memorial's writing area is `PLAQUE_TEXT`, also in `utils/quote_styles.py`.
