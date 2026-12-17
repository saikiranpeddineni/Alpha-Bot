# Gates: CEO Review Remediation & 20-Session Alignment (Alphadesk_002)

OWNS: backend/app/strategies/bb_squeeze.py, backend/app/strategies/pullback_rearm.py, backend/app/config.py, backend/app/core/engine.py, backend/app/brokers/alpaca.py, backend/app/brokers/alpaca_hardened.py, backend/tests/test_forensic_2026_12_15_fixes.py

Scope: Remediate all 5 findings from the 20-session / 1-minute empirical code review: (1) restore BB Squeeze afternoon window (end_time="16:00"), (2) restore PullbackRearm rearm_vol_z_min=1.0, (3) align Settings profit lock/defend/trail to 2.0/1.25/0.75 and fix engine.py fallback & indentation, (4) calibrate max_loss_per_trade_usd to 750.0, and (5) add TTL caching to AlpacaBroker.is_shortable().

- [x] G1: BB Squeeze preserves >=14:00 ET profitable window (end_time="16:00")
  CHECK: .venv\Scripts\python -m pytest backend/tests/test_forensic_2026_12_15_fixes.py -k test_bb_squeeze -v
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=c642506f2999f43f1929c51d41a2b87f743b07cd1a35de515e1fa0f1080b456e; exit=0; EXPECT=matched; output-sha256=1145f653e28d373593bb228b68c8f395f115d7670d9c72493b9e9d0bbfd3a906; output-bytes=747; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries

- [x] G2: PullbackRearm uses rearm_vol_z_min=1.0 while keeping 12:00 ET cutoff and candle body filter
  CHECK: .venv\Scripts\python -m pytest backend/tests/test_forensic_2026_12_15_fixes.py -k test_pullback_rearm -v
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=58f71bea4e1967028d16257a8411f7c082422b950d8acf13b2f4adb877003612; exit=0; EXPECT=matched; output-sha256=47c8363ceee8a3f8cdc3b52d8442304b423e911210c89424faf1f919666ed200; output-bytes=748; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries

- [x] G3: Config profit lock/defend/trail (2.0/1.25/0.75) and max_loss_per_trade_usd (750.0) calibrated
  CHECK: .venv\Scripts\python -m pytest backend/tests/test_forensic_2026_12_15_fixes.py -k "test_config_quarantines_and_loss_cap or test_intraday_peak_trailing_defend_floor_calculation" -v
  EXPECT: 2 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=f14996bf2ec656ffa8d43b4e6b68c3e8b22555ee5273e8a3b24bbbb96c69c602; exit=0; EXPECT=matched; output-sha256=5cbfad24a00329f294f4554b5e10687a65330d57b6fc9fd6407c29a76f4d930c; output-bytes=844; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries

- [x] G4: Both AlpacaBroker and AlpacaHardenedBroker is_shortable use TTL cache
  CHECK: .venv\Scripts\python -m pytest backend/tests/test_forensic_2026_12_15_fixes.py -k test_alpaca -v
  EXPECT: 2 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=5b85ec6c40a4f9584fe2c52e08537e9e423976eddfd2ce0247b5b7991a23a7c9; exit=0; EXPECT=matched; output-sha256=22a468763ce2afae457194e7f7f8f47ca5d1c7e15548ce3691a53c7971b0c89d; output-bytes=833; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries

- [x] G5: Full forensic, risk, two-tier, and PIS regression suite passes cleanly
  CHECK: .venv\Scripts\python -m pytest backend/tests/test_forensic_2026_12_15_fixes.py backend/tests/test_risk.py backend/tests/test_restrictions_and_exits_remediation.py backend/tests/test_two_tier_protection.py backend/tests/test_pis_early_invalidation.py backend/tests/test_pis_floor_tag_runner.py backend/tests/test_pis_noise_immunity.py -v
  EXPECT: 57 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=15bfa65d6a832b167dd756a69a68f7993ffa8fe338e5f750038b571927d02f50; exit=0; EXPECT=matched; output-sha256=a9e4fefd7aaf5c43abd6426e2e62733f445d46a6c3d46a4779f904813ee36bfd; output-bytes=6213; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries

- [x] G6: Git branch verified as Alphadesk_002
  CHECK: git branch --show-current
  EXPECT: Alphadesk_002
  EVIDENCE: automatic-evidence=v1; definition-sha256=8a8f3cfd03c7a36a941129578a96d8258e0312144e660ddeaa0d6cbececd8493; exit=0; EXPECT=matched; output-sha256=14a0ce25eae33ead12391f159b0d0d53e799c785e6bc49ec72fa16059c8baab9; output-bytes=14; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Alpha-Bot Master; path=9e8b76fe17e0/55 entries
