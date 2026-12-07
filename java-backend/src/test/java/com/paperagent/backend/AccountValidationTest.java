package com.paperagent.backend;

import jakarta.validation.Validation;
import jakarta.validation.Validator;
import org.junit.jupiter.api.Test;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;

import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

class AccountValidationTest {
    private final Validator validator = Validation.buildDefaultValidatorFactory().getValidator();

    @Test
    void registrationRequiresLettersNumbersAndEightCharacters() {
        assertFalse(validator.validate(new AccountController.Credentials("alice", "abc1234")).isEmpty());
        assertFalse(validator.validate(new AccountController.Credentials("alice", "abcdefgh")).isEmpty());
        assertFalse(validator.validate(new AccountController.Credentials("alice", "12345678")).isEmpty());
        assertTrue(validator.validate(new AccountController.Credentials("alice", "abc12345")).isEmpty());
        assertTrue(validator.validate(new AccountController.Credentials("alice", "密码 pass123")).isEmpty());
        assertFalse(validator.validate(new AccountController.Credentials("alice", "a1" + "字".repeat(25))).isEmpty());
        // Existing accounts created under the previous policy can still sign in.
        assertTrue(validator.validate(new AccountController.LoginCredentials("alice", "oldpasswordwithoutdigits")).isEmpty());
    }

    @Test
    void bcryptUsesSaltAndVerifiesTheSuppliedPassword() {
        BCryptPasswordEncoder encoder = new BCryptPasswordEncoder();
        String first = encoder.encode("admin0424");
        String second = encoder.encode("admin0424");
        assertNotEquals(first, second);
        assertNotEquals("admin0424", first);
        assertTrue(encoder.matches("admin0424", first));
        assertFalse(encoder.matches("wrong123", first));
    }
}
