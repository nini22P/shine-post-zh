use alloc::string::String;

/// Lightweight, zero-dependency `no_std` JSON cursor shared by all `config.json` parsers.
pub struct JsonCursor<'a> {
    b: &'a [u8],
    i: usize,
}

impl<'a> JsonCursor<'a> {
    pub fn from_bytes(bytes: &'a [u8]) -> Option<Self> {
        let s = core::str::from_utf8(bytes).ok()?.trim_start_matches('\u{feff}');
        Some(Self {
            b: s.as_bytes(),
            i: 0,
        })
    }

    #[inline]
    pub fn is_eof(&self) -> bool {
        self.i >= self.b.len()
    }

    #[inline]
    pub fn skip_ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\r' | b'\n') {
            self.i += 1;
        }
    }

    pub fn consume_char(&mut self, ch: char) -> bool {
        self.skip_ws();
        if self.i < self.b.len() && self.b[self.i] == ch as u8 {
            self.i += 1;
            true
        } else {
            false
        }
    }

    pub fn parse_string(&mut self) -> Option<String> {
        self.skip_ws();
        if self.i >= self.b.len() || self.b[self.i] != b'"' {
            return None;
        }
        self.i += 1;
        let mut out = String::new();
        while self.i < self.b.len() {
            let c = self.b[self.i];
            self.i += 1;
            if c == b'"' {
                return Some(out);
            }
            if c == b'\\' && self.i < self.b.len() {
                let esc = self.b[self.i];
                self.i += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    _ => out.push(esc as char),
                }
            } else {
                let start = self.i - 1;
                while self.i < self.b.len() && (self.b[self.i] & 0xC0) == 0x80 {
                    self.i += 1;
                }
                if let Ok(seg) = core::str::from_utf8(&self.b[start..self.i]) {
                    out.push_str(seg);
                }
            }
        }
        None
    }

    pub fn parse_bool(&mut self) -> Option<bool> {
        self.skip_ws();
        if self.b[self.i..].starts_with(b"true") {
            self.i += 4;
            Some(true)
        } else if self.b[self.i..].starts_with(b"false") {
            self.i += 5;
            Some(false)
        } else {
            None
        }
    }

    pub fn parse_f64(&mut self) -> Option<f64> {
        self.skip_ws();
        let start = self.i;
        if self.i < self.b.len() && self.b[self.i] == b'-' {
            self.i += 1;
        }
        while self.i < self.b.len()
            && (self.b[self.i].is_ascii_digit()
                || matches!(self.b[self.i], b'.' | b'e' | b'E' | b'+' | b'-'))
        {
            self.i += 1;
        }
        core::str::from_utf8(&self.b[start..self.i])
            .ok()?
            .parse::<f64>()
            .ok()
    }

    pub fn skip_value(&mut self) {
        self.skip_ws();
        if self.is_eof() {
            return;
        }
        match self.b[self.i] {
            b'"' => {
                let _ = self.parse_string();
            }
            b'{' | b'[' => {
                let mut depth = 0i32;
                let mut in_str = false;
                while self.i < self.b.len() {
                    let c = self.b[self.i];
                    self.i += 1;
                    if in_str {
                        if c == b'\\' && self.i < self.b.len() {
                            self.i += 1;
                        } else if c == b'"' {
                            in_str = false;
                        }
                    } else {
                        match c {
                            b'"' => in_str = true,
                            b'{' | b'[' => depth += 1,
                            b'}' | b']' => {
                                depth -= 1;
                                if depth <= 0 {
                                    break;
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }
            _ => {
                while self.i < self.b.len()
                    && !matches!(
                        self.b[self.i],
                        b',' | b'}' | b']' | b' ' | b'\t' | b'\r' | b'\n'
                    )
                {
                    self.i += 1;
                }
            }
        }
    }
}
