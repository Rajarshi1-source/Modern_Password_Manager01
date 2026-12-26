from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from push_notifications.models import APNSDevice, GCMDevice
import uuid

from .recovery_models_v2 import *  # noqa: F401,F403  Layered Recovery Mesh — Unit 1
from .time_locked_models import *  # noqa: F401,F403  Layered Recovery Mesh — Unit 2

# Create your models here.


# =============================================================================
# CRYSTALS-Kyber Post-Quantum Cryptography Models
# =============================================================================

class KyberKeyPair(models.Model):
    """
    Optimized model for storing post-quantum KEM key pairs: ML-KEM-768
    (FIPS 203) for new keys; rows from before the ML-KEM migration are
    round-3 Kyber768 and say so in ``algorithm``, which is authoritative.
    
    Key Sizes (NIST Level 3):
    - Public key: 1184 bytes
    - Private key: 2400 bytes
    - Ciphertext: 1088 bytes
    - Shared secret: 32 bytes
    
    Security Considerations:
    - The server holds public keys only: users' private keys never leave
      their devices (zero knowledge)
    - Keys have version numbers for rotation
    - Last used timestamp for auditing
    """
    
    # Primary key
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # User relationship
    user = models.ForeignKey(
        User, 
        on_delete=models.CASCADE, 
        related_name='kyber_keypairs',
        db_index=True
    )
    
    # Key material (binary fields for efficiency)
    public_key = models.BinaryField(
        max_length=1568,  # Kyber-1024 max size for future-proofing
        help_text="ML-KEM-768 or Kyber768 public key (1184 bytes); see algorithm"
    )
    
    # Key metadata
    key_version = models.IntegerField(
        default=1, 
        db_index=True,
        help_text="Key version for rotation support"
    )
    algorithm = models.CharField(
        max_length=50, 
        default='ML-KEM-768',
        help_text="liboqs KEM name: ML-KEM-768, or Kyber768 (legacy; no new keypairs)"
    )
    security_level = models.IntegerField(
        default=3,
        help_text="NIST security level (1, 3, or 5)"
    )
    
    # Status flags
    is_active = models.BooleanField(
        default=True, 
        db_index=True,
        help_text="Whether this key is currently active"
    )
    is_compromised = models.BooleanField(
        default=False,
        help_text="Flag if key is suspected compromised"
    )
    
    # Timestamps
    created_at = models.DateTimeField(
        default=timezone.now, 
        db_index=True
    )
    last_used = models.DateTimeField(
        auto_now=True,
        help_text="Last time key was used for encryption/decryption"
    )
    expires_at = models.DateTimeField(
        null=True, 
        blank=True,
        help_text="Optional key expiration time"
    )
    
    # Hybrid encryption support
    x25519_public_key = models.BinaryField(
        max_length=32,
        null=True,
        blank=True,
        help_text="Optional X25519 public key for hybrid mode"
    )
    
    # Usage statistics
    encryption_count = models.IntegerField(
        default=0,
        help_text="Number of times key used for encryption"
    )
    decryption_count = models.IntegerField(
        default=0,
        help_text="Number of times key used for decryption"
    )
    
    class Meta:
        db_table = 'kyber_keypairs'
        verbose_name = 'Kyber Key Pair'
        verbose_name_plural = 'Kyber Key Pairs'
        ordering = ['-created_at']
        
        indexes = [
            # Composite indexes for common queries
            models.Index(
                fields=['user', 'is_active'],
                name='idx_kyber_user_active'
            ),
            models.Index(
                fields=['user', 'key_version'],
                name='idx_kyber_user_version'
            ),
            models.Index(
                fields=['created_at'],
                name='idx_kyber_created'
            ),
            models.Index(
                fields=['key_version', 'is_active'],
                name='idx_kyber_version_active'
            ),
            models.Index(
                fields=['user', 'algorithm', 'is_active'],
                name='idx_kyber_user_algo_active'
            ),
        ]
        
        constraints = [
            # Only one active key per user per version
            models.UniqueConstraint(
                fields=['user', 'key_version'],
                condition=models.Q(is_active=True),
                name='unique_active_key_per_version'
            ),
        ]
    
    def __str__(self):
        return f"Kyber KeyPair v{self.key_version} for {self.user.username}"
    
    @property
    def public_key_size(self) -> int:
        """Get public key size in bytes."""
        return len(self.public_key) if self.public_key else 0
    
    @property
    def is_expired(self) -> bool:
        """Check if key has expired."""
        if self.expires_at is None:
            return False
        return timezone.now() > self.expires_at
    
    @property
    def is_usable(self) -> bool:
        """Check if key can be used."""
        return self.is_active and not self.is_compromised and not self.is_expired
    
    def increment_encryption_count(self):
        """Increment encryption counter."""
        self.encryption_count += 1
        self.save(update_fields=['encryption_count', 'last_used'])
    
    def increment_decryption_count(self):
        """Increment decryption counter."""
        self.decryption_count += 1
        self.save(update_fields=['decryption_count', 'last_used'])
    
    def mark_compromised(self, reason: str = None):
        """Mark key as compromised."""
        self.is_compromised = True
        self.is_active = False
        self.save(update_fields=['is_compromised', 'is_active'])
    
    def deactivate(self):
        """Deactivate the key."""
        self.is_active = False
        self.save(update_fields=['is_active'])


class KyberSession(models.Model):
    """
    Model for storing Kyber session keys and shared secrets.
    
    Used for:
    - Caching derived session keys
    - Implementing forward secrecy
    - Audit logging of key exchanges
    """
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='kyber_sessions'
    )
    keypair = models.ForeignKey(
        KyberKeyPair,
        on_delete=models.CASCADE,
        related_name='sessions'
    )
    
    # Session identifier
    session_id = models.CharField(
        max_length=128,
        unique=True,
        db_index=True
    )
    
    # Kyber encapsulation data
    ciphertext = models.BinaryField(
        help_text="Kyber ciphertext from encapsulation"
    )
    
    # Derived key material (encrypted at rest)
    encrypted_shared_secret = models.BinaryField(
        null=True,
        blank=True,
        help_text="Encrypted shared secret (if persisted)"
    )
    
    # Session metadata
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    
    # Client information
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    
    # Status
    is_active = models.BooleanField(default=True)
    
    class Meta:
        db_table = 'kyber_sessions'
        verbose_name = 'Kyber Session'
        verbose_name_plural = 'Kyber Sessions'
        
        indexes = [
            models.Index(fields=['user', 'is_active']),
            models.Index(fields=['session_id']),
            models.Index(fields=['expires_at']),
        ]
    
    def __str__(self):
        return f"Kyber Session {self.session_id[:8]}... for {self.user.username}"
    
    @property
    def is_expired(self) -> bool:
        """Check if session has expired."""
        return timezone.now() > self.expires_at
    
    @property
    def is_valid(self) -> bool:
        """Check if session is valid and active."""
        return self.is_active and not self.is_expired

class TwoFactorAuth(models.Model):
    """Model for storing two-factor authentication settings"""
    MFA_TYPES = (
        ('totp', 'Time-based OTP'),
        ('authy', 'Authy TOTP'),
        ('push', 'Push Notification'),
    )
    
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    is_enabled = models.BooleanField(default=False)
    mfa_type = models.CharField(max_length=10, choices=MFA_TYPES, default='totp')
    secret_key = models.CharField(max_length=32, blank=True)
    backup_codes = models.TextField(blank=True, help_text="Comma-separated backup codes")
    authy_id = models.CharField(max_length=50, blank=True)
    phone_number = models.CharField(max_length=15, blank=True)
    country_code = models.CharField(max_length=5, default='1')
    last_used = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"2FA for {self.user.username}"
    
    def get_device_for_push(self):
        """Get the user's mobile device for push notifications"""
        try:
            # Try to get iOS device first
            device = APNSDevice.objects.filter(user=self.user).first()
            if device:
                return device, 'apns'
                
            # Fall back to Android device
            device = GCMDevice.objects.filter(user=self.user).first()
            if device:
                return device, 'gcm'
                
            return None, None
        except:
            return None, None

class UserSalt(models.Model):
    """Store unique salt for each user's key derivation"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='auth_salt')
    salt = models.BinaryField()
    auth_hash = models.BinaryField()  # For verifying master password
    # Bumped by every completed email reset, which the reset token covers, so
    # a link works once even when the reset keeps the same auth_hash
    reset_generation = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Salt for {self.user.username}"
        
    def get_salt_b64(self):
        """Get base64 encoded salt"""
        import base64
        return base64.b64encode(self.salt).decode('utf-8')

class LoginVerifierState(models.Model):
    """Marks an account whose Django password is a client-derived login
    verifier (see ``auth_module/login_verifier.py``) rather than the raw
    master password. No row: the account has not signed in since the
    verifier was introduced."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='login_verifier_state')
    scheme = models.CharField(max_length=16, default='lv1')
    set_at = models.DateTimeField(default=timezone.now)
    # Set when a reset or recovery ends every session: access tokens issued
    # before it are refused (refresh tokens are blacklisted outright).
    sessions_revoked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Login verifier ({self.scheme}) for {self.user.username}"


class RecoveryNotice(models.Model):
    """An email and in-app notice of a recovery or reset on the account, with
    a "this wasn't me" link valid until ``cancel_until`` (see
    ``auth_module/recovery_notice.py``). Only a SHA-256 of the link's token is
    stored."""
    EVENTS = (
        ('reset_requested', 'Password reset requested'),
        ('reset_completed', 'Password reset completed'),
        ('recovery_completed', 'Vault recovery completed'),
        ('passkey_recovery_started', 'Passkey recovery started'),
        ('passkey_recovery_completed', 'Passkey recovery completed'),
        ('guardian_recovery_started', 'Guardian recovery started'),
        ('guardian_recovery_completed', 'Guardian recovery completed'),
        ('social_recovery_started', 'Social recovery started'),
        ('social_recovery_completed', 'Social recovery completed'),
        ('account_unlocked', 'Account unlocked by support'),
        ('vault_key_replaced', 'Vault key replaced'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recovery_notices')
    event = models.CharField(max_length=32, choices=EVENTS)
    created_at = models.DateTimeField(default=timezone.now)
    # When the event happened, which an outage can put well before created_at.
    occurred_at = models.DateTimeField(null=True, blank=True)
    cancel_until = models.DateTimeField()
    cancel_token_hash = models.CharField(max_length=64, unique=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True, default='')
    email_sent = models.BooleanField(default=False)
    # Its cancel is what disabled the account, and support has not restored it.
    locked_account = models.BooleanField(default=False)
    # The factor a vault recovery used; support's unlock revokes it, since
    # whoever completed the recovery holds its secret.
    recovery_factor = models.ForeignKey('RecoveryWrappedDEK', null=True, blank=True,
                                        on_delete=models.SET_NULL, related_name='+')
    # On an account_unlocked notice: the owner has said they changed the stored
    # passwords, which ends the in-app warning.
    exposure_acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'])]

    def __str__(self):
        return f"{self.event} notice for {self.user.username}"


class PendingRecoveryNotice(models.Model):
    """Outbox of recovery notices: written in the transaction of the account
    change it reports, so a crash or a broker outage after the commit cannot
    lose the notice. Deleted once the notice is written and emailed (see
    ``deliver_pending_notice`` in ``auth_module/recovery_notice.py``). Holds no
    secret: the cancel token does not exist until delivery."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    event = models.CharField(max_length=32, choices=RecoveryNotice.EVENTS)
    occurred_at = models.DateTimeField(default=timezone.now)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True, default='')
    recovery_factor = models.ForeignKey('RecoveryWrappedDEK', null=True, blank=True,
                                        on_delete=models.SET_NULL, related_name='+')
    # Set in the commit that writes the notice; from then on only the email is left.
    notice = models.ForeignKey(RecoveryNotice, null=True, blank=True,
                               on_delete=models.CASCADE, related_name='+')
    attempts = models.PositiveIntegerField(default=0)
    # Also the lease of the worker delivering it: nobody else takes it until then.
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self):
        return f"Pending {self.event} notice {self.id}"


class PushAuth(models.Model):
    """Model for storing push authentication requests"""
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('denied', 'Denied'),
        ('expired', 'Expired'),
    )
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_auths')
    request_id = models.CharField(max_length=64, unique=True)
    authy_uuid = models.CharField(max_length=64, blank=True, null=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    
    def __str__(self):
        return f"Push auth for {self.user.username} ({self.status})"
    
    def is_valid(self):
        """Check if the request is still valid"""
        from django.utils import timezone
        return self.status == 'pending' and self.expires_at > timezone.now()

class RecoveryKey(models.Model):
    """Model for storing recovery key data"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='recovery_key')
    encrypted_vault = models.TextField(help_text="Encrypted vault data with recovery key")
    salt = models.CharField(max_length=255, help_text="Salt used for key derivation")
    method = models.CharField(max_length=50, default='recovery-key', help_text="Encryption method used")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Recovery Key"
        verbose_name_plural = "Recovery Keys"
    
    def __str__(self):
        return f"Recovery Key for {self.user.username}"

class UserPasskey(models.Model):
    """Model for storing WebAuthn/passkey credentials"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='passkeys')
    credential_id = models.BinaryField(unique=True)
    public_key = models.BinaryField()
    sign_count = models.IntegerField(default=0)
    rp_id = models.CharField(max_length=253)  # Relying Party ID (your domain)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    device_type = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        unique_together = ('user', 'credential_id')
        
    def __str__(self):
        return f"Passkey for {self.user.username}"
