# Authentication Enhancements - Quick Reference Guide

Quick reference for the authentication enhancements.

---

## 🔄 1. Refresh Token Family (JWT)

### Backend - Already Configured ✅

No action needed. The settings are already configured in `settings.py`:

```python
SIMPLE_JWT = {
    'REFRESH_TOKEN_ROTATE_ON_USE': True,
    'REFRESH_TOKEN_FAMILY_MAX_SIZE': 5,
}
```

### Frontend - Use Refresh Tokens

```javascript
// Token refresh is automatic, but if you need manual refresh:
import axios from 'axios';

const refreshAccessToken = async () => {
  try {
    const refreshToken = localStorage.getItem('refreshToken');
    const response = await axios.post('/api/auth/token/refresh/', {
      refresh: refreshToken
    });
    
    // Store new tokens
    localStorage.setItem('token', response.data.access);
    localStorage.setItem('refreshToken', response.data.refresh);
    
    // Update axios default header
    axios.defaults.headers.common['Authorization'] = `Bearer ${response.data.access}`;
  } catch (error) {
    // Refresh failed - redirect to login
    window.location.href = '/login';
  }
};
```

---

## 🌐 2. IP Whitelisting

### Enable IP Whitelisting

**In `.env` file:**

```env
# Enable the feature
IP_WHITELISTING_ENABLED=True

# Define allowed IPs
ALLOWED_IP_RANGES=192.168.1.0/24,10.0.0.0/8,203.0.113.100
```

### Common Configurations

```env
# Office network only
ALLOWED_IP_RANGES=203.0.113.0/24

# Multiple office locations
ALLOWED_IP_RANGES=203.0.113.0/24,198.51.100.0/24

# Office + specific remote IPs
ALLOWED_IP_RANGES=203.0.113.0/24,198.51.100.50,198.51.100.51

# Disable IP whitelisting
IP_WHITELISTING_ENABLED=False
```

### Testing IP Whitelist

```bash
# Check your current IP
curl https://api.ipify.org

# Test access
curl http://localhost:8000/api/vault/ \
  -H "Authorization: Bearer <YOUR_TOKEN>"

# Expected responses:
# - 200 OK (if IP is allowed)
# - 403 Forbidden (if IP is blocked)
```

---

## 🔐 3. Biometric Re-authentication

> **Removed:** the `BiometricReauth` component and `useBiometricReauth` hook no longer exist. They were never used, and the password fallback sent the typed master password to the server.

---

## 🐛 Troubleshooting

### IP Whitelisting Blocking Access

```python
# Temporarily disable in settings.py or .env
IP_WHITELISTING_ENABLED=False

# Or add your IP to whitelist
ALLOWED_IP_RANGES=your.ip.address.here
```

### Token Refresh Failing

```javascript
// Check token expiration
const token = localStorage.getItem('token');
if (token) {
  const payload = JSON.parse(atob(token.split('.')[1]));
  const expiresAt = new Date(payload.exp * 1000);
  console.log('Token expires at:', expiresAt);
}
```

---

## 📚 Additional Resources

- Full documentation: `AUTHENTICATION_ENHANCEMENTS_IMPLEMENTED.md`
- Original recommendations: `AUTHENTICATION_ANALYSIS_AND_RECOMMENDATIONS.md`

---

**Last Updated:** October 20, 2025  
**Version:** 1.0

