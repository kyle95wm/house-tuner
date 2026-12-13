import ipaddress

from cryptography import x509

from app.tls import ensure_certificate, tls_paths


def test_certificate_created_once_with_lan_ip(tmp_path):
    assert ensure_certificate(tmp_path, ["192.168.1.20"], ["localhost"]) is True
    key, crt = tls_paths(tmp_path)
    first = crt.read_bytes()
    assert oct(key.stat().st_mode & 0o777) == "0o600"

    cert = x509.load_pem_x509_certificate(first)
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert ipaddress.ip_address("192.168.1.20") in sans.get_values_for_type(x509.IPAddress)
    assert (cert.not_valid_after_utc - cert.not_valid_before_utc).days > 365 * 19

    # A second start keeps the same certificate (the TV app has it built in).
    assert ensure_certificate(tmp_path, ["192.168.1.20"], []) is False
    assert crt.read_bytes() == first
