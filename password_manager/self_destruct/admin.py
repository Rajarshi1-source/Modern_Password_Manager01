from django.contrib import admin

from .models import SelfDestructEvent, SelfDestructPolicy


@admin.register(SelfDestructPolicy)
class SelfDestructPolicyAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'user', 'vault_item_id', 'status',
        'expires_at', 'max_uses', 'access_count',
        'created_at',
    )
    list_filter = ('status',)
    search_fields = ('user__email', 'vault_item_id')
    # A policy is put on an item only through the API, which checks whose item it is and
    # takes the lock that keeps the purge (tasks.py) from deleting it meanwhile.
    readonly_fields = ('user', 'vault_item_id', 'created_at', 'updated_at', 'last_accessed_at', 'access_count')

    def has_add_permission(self, request):
        return False


@admin.register(SelfDestructEvent)
class SelfDestructEventAdmin(admin.ModelAdmin):
    list_display = ('id', 'policy', 'decision', 'reason', 'ip', 'created_at')
    list_filter = ('decision',)
    readonly_fields = ('created_at',)
