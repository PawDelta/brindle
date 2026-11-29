#[test]
fn parses_progress() {
    assert_eq!("50".parse::<u8>(), Ok(50));
}

#[test]
fn rejects_invalid_progress() {
    assert!("ready".parse::<u8>().is_err());
}
