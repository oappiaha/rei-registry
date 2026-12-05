# Journal and optional phone — review candidate

Journal uses a dedicated full-width editorial layout. Video posters open an allowlisted YouTube/Vimeo player on explicit play; genuine gallery photos keep the viewer. Video poster and gallery data are separate. Authentic article numbering stays; synthetic photo numbering is removed. Shared header, World empty state, navigation and motion remain.

Signup accepts an optional international contact number with explicit +country code. Server canonicalization uses phonenumberslite/E.164. A pending number is copied only when creating an account after email proof; existing profile data is preserved. Consumed-link pending data and erased-account phones are cleared. Supplying a number grants no SMS permission and does not change the email subscription checkbox. Invalid input keeps fields and choice.

Requires migration0019 and updated dependency lock before a future production rollout. Downgrade refuses to discard collected phone data. No production deployment in this review.

Verified126 backend tests, Ruff, JS syntax,77 independent Chromium/WebKit mobile/desktop interactions, real YouTube frames, local signup→confirmation→stored phone, privacy/CSRF/replay and reduced-motion preservation. Physical phone review remains separate.
