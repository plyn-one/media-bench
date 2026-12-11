# Headless media compatibility bench

Public development tests for upstream tools on generated media. No user files, secrets, production jobs or private configuration. GitHub Actions is used only for software testing.

The initial pass compares FFmpeg, MakeMyClip CLI and Cutscene CLI on a generated 12-second video with test tone. FFprobe/FFmpeg independently check duration, dimensions, decodability, A/V duration difference and source immutability. Modes do not yet test identical end-to-end edits: the reference combines two cuts and changes speed, MakeMyClip checks individual trims, Cutscene checks assembly and vertical rendering. ASR, pitch preservation, semantic editing and tenant isolation are not yet covered.

MakeMyClip is installed at 0.7.0. The first Cutscene discovery run records the upstream commit fetched; lock it before comparative measurements. No sample media from upstream is used.

Run locally in an isolated Linux environment: `python3 bench.py baseline`. The two candidate modes require their CLI installed as described in the CI workflow. Inputs and outputs are temporary.
