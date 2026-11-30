"""Tests for the shared ConnectorChannels channel-building helper."""

from unittest.mock import Mock, patch

from tac import TACConfig

from tac_google.connectors._channels import ConnectorChannels


def make_tac(rcs_sender_id: str | None = None, whatsapp_number: str | None = None) -> Mock:
    tac = Mock()
    tac.config = Mock(rcs_sender_id=rcs_sender_id, whatsapp_number=whatsapp_number)
    return tac


class TestSmsAndChatAlwaysBuilt:
    def test_sms_built_even_with_no_config(self):
        with patch("tac_google.connectors._channels.SMSChannel") as mock_sms_channel:
            tac = make_tac()
            channels = ConnectorChannels(tac=tac)

        mock_sms_channel.assert_called_once_with(tac=tac, config=None)
        assert channels.sms is mock_sms_channel.return_value

    def test_chat_built_even_with_no_config(self):
        with patch("tac_google.connectors._channels.ChatChannel") as mock_chat_channel:
            tac = make_tac()
            channels = ConnectorChannels(tac=tac)

        mock_chat_channel.assert_called_once_with(tac=tac, config=None)
        assert channels.chat is mock_chat_channel.return_value


class TestRcsAndWhatsappGatedOnResource:
    def test_rcs_built_when_rcs_sender_id_configured(self):
        with patch("tac_google.connectors._channels.RCSChannel") as mock_rcs_channel:
            tac = make_tac(rcs_sender_id="rcs_sender_123")
            rcs_config = Mock()
            channels = ConnectorChannels(tac=tac, rcs_config=rcs_config)

        mock_rcs_channel.assert_called_once_with(tac=tac, config=rcs_config)
        assert channels.rcs is mock_rcs_channel.return_value

    def test_rcs_not_built_when_rcs_sender_id_not_configured_even_with_config_passed(self):
        with patch("tac_google.connectors._channels.RCSChannel") as mock_rcs_channel:
            channels = ConnectorChannels(tac=make_tac(), rcs_config=Mock())

        mock_rcs_channel.assert_not_called()
        assert channels.rcs is None

    def test_whatsapp_built_when_whatsapp_number_configured(self):
        with patch("tac_google.connectors._channels.WhatsAppChannel") as mock_whatsapp_channel:
            tac = make_tac(whatsapp_number="whatsapp:+15550001234")
            whatsapp_config = Mock()
            channels = ConnectorChannels(tac=tac, whatsapp_config=whatsapp_config)

        mock_whatsapp_channel.assert_called_once_with(tac=tac, config=whatsapp_config)
        assert channels.whatsapp is mock_whatsapp_channel.return_value

    def test_whatsapp_not_built_when_whatsapp_number_not_configured(self):
        with patch("tac_google.connectors._channels.WhatsAppChannel") as mock_whatsapp_channel:
            channels = ConnectorChannels(tac=make_tac(), whatsapp_config=Mock())

        mock_whatsapp_channel.assert_not_called()
        assert channels.whatsapp is None


def make_real_config(**senders: list[str]) -> TACConfig:
    return TACConfig(
        account_sid="AC" + "0" * 32,
        auth_token="token",
        api_key="SK" + "0" * 32,
        api_secret="secret",
        conversation_configuration_id="conv_configuration_x",
        **senders,
    )


class TestMultipleSenders:
    """Plural allowlists (TAC 2.6.0+) must gate RCS/WhatsApp through the back-filled default."""

    def test_rcs_built_when_only_plural_sender_ids_configured(self):
        tac = Mock(
            config=make_real_config(phone_numbers=["+15550001"], rcs_sender_ids=["rcs_a", "rcs_b"])
        )
        with patch("tac_google.connectors._channels.RCSChannel") as mock_rcs_channel:
            channels = ConnectorChannels(tac=tac)

        mock_rcs_channel.assert_called_once_with(tac=tac, config=None)
        assert channels.rcs is mock_rcs_channel.return_value

    def test_whatsapp_built_when_only_plural_numbers_configured(self):
        tac = Mock(
            config=make_real_config(
                phone_numbers=["+15550001"],
                whatsapp_numbers=["whatsapp:+15550001", "whatsapp:+15550002"],
            )
        )
        with patch("tac_google.connectors._channels.WhatsAppChannel") as mock_whatsapp_channel:
            channels = ConnectorChannels(tac=tac)

        mock_whatsapp_channel.assert_called_once_with(tac=tac, config=None)
        assert channels.whatsapp is mock_whatsapp_channel.return_value

    def test_channels_not_built_with_empty_allowlists(self):
        tac = Mock(config=make_real_config(phone_numbers=["+15550001", "+15550002"]))
        with (
            patch("tac_google.connectors._channels.RCSChannel") as mock_rcs_channel,
            patch("tac_google.connectors._channels.WhatsAppChannel") as mock_whatsapp_channel,
        ):
            channels = ConnectorChannels(tac=tac)

        mock_rcs_channel.assert_not_called()
        mock_whatsapp_channel.assert_not_called()
        assert channels.rcs is None
        assert channels.whatsapp is None

    def test_default_sender_is_first_allowlist_entry(self):
        config = make_real_config(phone_numbers=["+15550001", "+15550002"])
        assert config.phone_number == "+15550001"
        assert config.phone_numbers == ["+15550001", "+15550002"]

    def test_singular_sender_back_fills_allowlist(self):
        config = TACConfig(
            account_sid="AC" + "0" * 32,
            auth_token="token",
            api_key="SK" + "0" * 32,
            api_secret="secret",
            conversation_configuration_id="conv_configuration_x",
            phone_number="+15550001",
        )
        assert config.phone_numbers == ["+15550001"]
