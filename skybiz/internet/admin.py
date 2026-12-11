from django.contrib import admin
from .models import Package, UserProfile, ContactMessage, BusinessQuoteRequest, SpeedTestResult, IPGeoInfo

admin.site.register(Package)
admin.site.register(UserProfile)
admin.site.register(ContactMessage)
admin.site.register(BusinessQuoteRequest)
admin.site.register(SpeedTestResult)

@admin.register(IPGeoInfo)
class IPGeoInfoAdmin(admin.ModelAdmin):
    list_display   = ('ip_address', 'country_code', 'city', 'region_name', 'isp', 'org', 'fetched_at')
    search_fields  = ('ip_address', 'country', 'city', 'isp', 'org')
    list_filter    = ('country_code',)
    readonly_fields = ('fetched_at',)
    ordering       = ('-fetched_at',)
