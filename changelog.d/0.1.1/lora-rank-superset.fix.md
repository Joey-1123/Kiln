Recipe LoRA rank bounds are now a superset of the fish trainer schema: the
duplicate `LoraConfig` in the fish tree allows `r: 0` (the first-class
full-fine-tuning switch) and ranks above 256, but the Kiln recipe schema
(`config/schema.py`) rejected both. A contract test now pins the superset
(rank 0, 1, 256, 1024 all load) and that negative ranks still fail validation,
so a config the trainer accepts can never be refused by the CLI front door.