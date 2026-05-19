# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from gateway.config import load_config


class TestAckConfigParsing:
    def test_ack_parsed_from_yaml(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
ack:
  slack:
    emoji: "rocket"
  whatsapp:
    read_receipts: "true"
"""
        )
        cfg = load_config(config_file)
        assert cfg.ack is not None
        assert cfg.ack.slack == {"emoji": "rocket"}

    def test_ack_none_when_not_configured(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("port: 8000\n")
        cfg = load_config(config_file)
        assert cfg.ack is None
