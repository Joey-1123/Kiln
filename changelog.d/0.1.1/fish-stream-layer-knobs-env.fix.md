Forward fish's layer-streaming tier knobs from the environment in the trainer
bridge: KILN_STREAM_SOURCE and KILN_STREAM_DISK_KIND now map to fish's
training.stream_source / stream_disk_kind. This lets low-RAM, non-NVMe research
boxes exercise the disk tier via fish's documented explicit override instead of
being stopped by the NVMe policy guard. Defaults are unchanged; fish validates
the values and prints a loud notice when the detected disk kind is overridden.
