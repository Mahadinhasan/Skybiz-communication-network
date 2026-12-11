from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User, Group
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.core.mail import send_mail
from django.conf import settings
from twilio.rest import Client
from .models import Package, ContactMessage, BusinessQuoteRequest, UserProfile, SpeedTestResult, IPGeoInfo, Branch, NewsTicker, FooterLocation, CarouselImage
from .forms import AdminLoginForm, AdminRegistrationForm, BranchForm, ImageUploadForm, FooterLocationForm
from django.db.models import Avg, Count, Q
from django.db.models.functions import TruncDate
from datetime import timedelta
from django.utils import timezone
import ipaddress
import logging
import math
from django.views.decorators.csrf import csrf_exempt

# Configure logging
logger = logging.getLogger(__name__)

MAX_SPEEDTEST_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB hard cap against abuse


def get_client_ip(request):
    """Extract and validate the real client IP from headers (works behind proxies/nginx)."""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    candidate = x_forwarded_for.split(',')[0].strip() if x_forwarded_for else request.META.get('REMOTE_ADDR', '127.0.0.1')
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return '127.0.0.1'


def fetch_geo_for_ip(ip):
    """
    Return a dict of geolocation data for `ip`.
    1. Validate IP format and skip private/loopback/reserved addresses.
    2. Check IPGeoInfo cache (24-hour TTL).
    3. If missing or stale, query ip-api.com and upsert the cache row.
    Returns a dict on success, None on failure.
    """
    import requests as req

    try:
        ip_obj = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        logger.warning(f'Invalid IP passed to fetch_geo_for_ip: {ip!r}')
        return None

    ip_str = str(ip_obj)
    if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved or ip_obj.is_link_local or ip_obj.is_multicast:
        return {
            'ip': ip_str, 'country': 'Local Network', 'country_code': 'LO',
            'region_name': '', 'city': 'Localhost', 'isp': 'Private Network',
            'org': '', 'asn': '', 'lat': None, 'lon': None, 'timezone': '',
        }

    # Check cache
    cached = IPGeoInfo.objects.filter(ip_address=ip_str).first()
    if cached and not cached.is_stale():
        return {
            'ip':          cached.ip_address,
            'country':     cached.country,
            'country_code': cached.country_code,
            'region_name': cached.region_name,
            'city':        cached.city,
            'isp':         cached.isp,
            'org':         cached.org,
            'asn':         cached.asn,
            'lat':         cached.latitude,
            'lon':         cached.longitude,
            'timezone':    cached.timezone,
        }

    # Query ip-api.com
    try:
        api_url = (
            f'http://ip-api.com/json/{ip_str}'
            '?fields=status,message,country,countryCode,regionName,city,'
            'isp,org,as,lat,lon,timezone,query'
        )
        r = req.get(api_url, timeout=6)
        data = r.json()
    except Exception as e:
        logger.warning(f'ip-api.com request failed for {ip_str}: {e}')
        return None

    if data.get('status') != 'success':
        logger.warning(f'ip-api.com returned non-success for {ip_str}: {data}')
        return None

    # Parse ASN (field 'as' looks like 'AS24122 BRACNet Ltd.')
    as_raw = data.get('as', '')
    asn_code = as_raw.split(' ')[0] if as_raw else ''

    # Upsert cache
    IPGeoInfo.objects.update_or_create(
        ip_address=ip_str,
        defaults=dict(
            country=data.get('country', ''),
            country_code=data.get('countryCode', ''),
            region_name=data.get('regionName', ''),
            city=data.get('city', ''),
            isp=data.get('isp', ''),
            org=data.get('org', ''),
            asn=asn_code,
            latitude=data.get('lat'),
            longitude=data.get('lon'),
            timezone=data.get('timezone', ''),
        )
    )

    return {
        'ip':          data.get('query', ip_str),
        'country':     data.get('country', ''),
        'country_code': data.get('countryCode', ''),
        'region_name': data.get('regionName', ''),
        'city':        data.get('city', ''),
        'isp':         data.get('isp', ''),
        'org':         data.get('org', ''),
        'asn':         asn_code,
        'lat':         data.get('lat'),
        'lon':         data.get('lon'),
        'timezone':    data.get('timezone', ''),
    }


def speedtest_ip_info(request):
    """
    API endpoint: GET /speedtest/ip-info/
    Returns JSON with geolocation info for the requesting client IP.
    Uses IPGeoInfo model as a 24-hour server-side cache.
    """
    client_ip = get_client_ip(request)
    try:
        geo = fetch_geo_for_ip(client_ip)
    except Exception as e:
        logger.warning(f'Failed to resolve geolocation for {client_ip}: {e}')
        geo = None

    if geo is None:
        return JsonResponse({'success': False, 'error': 'Could not fetch geolocation'}, status=502)

    response = JsonResponse({'success': True, **geo})
    response['Cache-Control'] = 'private, max-age=3600'  # browser cache 1h
    return response


def home(request):
    popular_packages = Package.objects.filter(is_popular=True)[:12]
    carousel_images = CarouselImage.objects.filter(is_active=True).order_by('-created_at')[:5]
    branches = Branch.objects.filter(is_active=True)
    return render(request, 'home.html', {
        'popular_packages': popular_packages,
        'carousel_images': carousel_images,
        'branches': branches,
    })

def packages(request):
    all_pkgs = list(Package.objects.all())
    residential_packages = [p for p in all_pkgs if p.package_type == 'residential']
    business_packages = [p for p in all_pkgs if p.package_type == 'business']
    return render(request, 'packages.html', {
        'residential_packages': residential_packages,
        'business_packages': business_packages
    })

def services(request):
    return render(request,'services.html')

def news_ticker(request):
    news = NewsTicker.objects.filter(is_active=True)
    return {'news_ticker': news}

def business(request):
    if request.method == 'POST':
        company_name = request.POST.get('company_name')
        contact_person = request.POST.get('contact_person')
        email = request.POST.get('email')
        phone = request.POST.get('phone')
        bandwidth = request.POST.get('bandwidth')
        requirements = request.POST.get('requirements')
        
        BusinessQuoteRequest.objects.create(
            company_name=company_name,
            contact_person=contact_person,
            email=email,
            phone=phone,
            bandwidth=bandwidth,
            requirements=requirements
        )
        messages.success(request, 'Your quote request has been submitted successfully!')
        return redirect('business')
    
    return render(request, 'business.html')

def about(request):
    return render(request, 'about.html')

def contact(request):
    if request.method == 'POST':
        name = request.POST.get('name')
        email = request.POST.get('email')
        phone = request.POST.get('phone')
        subject = request.POST.get('subject')
        message = request.POST.get('message')
        
        # Save to database (without phone field)
        ContactMessage.objects.create(
            name=name,
            email=email,
            subject=subject,
            message=message
        )
        if phone:
            try:
                # Send WhatsApp message via Twilio
                twilio_client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
                whatsapp_message = f"New contact message from {name} ({email}, {phone}): {message}"
                twilio_client.messages.create(
                    body=whatsapp_message,
                    from_=f'whatsapp:{settings.TWILIO_WHATSAPP_NUMBER}',
                    to=f'whatsapp:{phone}'
                )
                logger.info(f"WhatsApp message sent to {phone}")
            except Exception as e:
                logger.error(f"Failed to send WhatsApp message: {str(e)}")
                messages.error(request, f"Failed to send WhatsApp message: {str(e)}")
                return redirect('contact')
        # Only mail feature enabled, WhatsApp feature is temporarily disabled
        messages.success(request, 'Thank you for your message! We will get back to you soon.')
        return redirect('contact')
    branches = Branch.objects.filter(is_active=True)
    return render(request, 'contact.html',{'branches': branches})


@login_required
def admin_panel(request):#Admin_panel feature
    if not request.user.is_staff:
        messages.error(request, 'You must be an admin to access this page.')
        return redirect('home')

    if request.method == 'POST':
        action = request.POST.get('action')
        
        if action == 'login':
            username = request.POST.get('username')
            password = request.POST.get('password')
            user = authenticate(request, username=username, password=password)
            if user is not None and user.is_staff:
                login(request, user)
                messages.success(request, 'Logged in successfully.')
            else:
                messages.error(request, 'Invalid credentials or not an admin user.')
            return redirect('admin_panel')
        
        elif action == 'logout':
            logout(request)
            messages.success(request, 'Logged out successfully.')
            return redirect('home')
        
        # Add User
        elif action == 'add_user':
            username = request.POST.get('username', '').strip()
            email = request.POST.get('email', '').strip()
            password = request.POST.get('password', '')
            role = request.POST.get('role', 'user')
            
            if role == 'superadmin' and not request.user.is_superuser:
                messages.error(request, 'Only a Super Admin can create Super Admin accounts.')
                return redirect('admin_panel')

            try:
                if User.objects.filter(username=username).exists():
                    messages.error(request, 'Username already exists.')
                else:
                    user = User.objects.create_user(username=username, email=email, password=password)
                    
                    if role == 'superadmin':
                        user.is_superuser = True
                        user.is_staff = True
                    else:  # user
                        user.is_superuser = False
                        user.is_staff = False
                    user.save()
                    
                    UserProfile.objects.get_or_create(user=user)
                    label = 'Super Admin' if role == 'superadmin' else 'User'
                    messages.success(request, f'User {username} added successfully as {label}.')
            except Exception as e:
                messages.error(request, f'Failed to add user: {str(e)}')
        
        # Edit User
        elif action == 'edit_user':
            user_id = request.POST.get('user_id')
            username = request.POST.get('username', '').strip()
            email = request.POST.get('email', '').strip()
            password = request.POST.get('password', '')
            role = request.POST.get('role')
            
            try:
                user = User.objects.get(id=user_id)
                if (user.is_superuser or role == 'superadmin') and not request.user.is_superuser:
                    messages.error(request, 'Only a Super Admin can modify Super Admin accounts.')
                    return redirect('admin_panel')

                user.username = username
                user.email = email
                if password:
                    user.set_password(password)
                
                if role == 'superadmin':
                    user.is_superuser = True
                    user.is_staff = True
                else:
                    user.is_superuser = False
                    user.is_staff = False
                user.save()
                
                messages.success(request, f'User {username} updated successfully.')
            except User.DoesNotExist:
                messages.error(request, 'User not found.')
            except Exception as e:
                messages.error(request, f'Failed to update user: {str(e)}')
        
        # Delete User
        elif action == 'delete_user':
            user_id = request.POST.get('user_id')
            try:
                user = User.objects.get(id=user_id)
                if user.id == request.user.id:
                    messages.error(request, 'You cannot delete your own account.')
                    return redirect('admin_panel')
                if user.is_superuser and not request.user.is_superuser:
                    messages.error(request, 'Only a Super Admin can delete Super Admin accounts.')
                    return redirect('admin_panel')
                username = user.username
                user.delete()
                messages.success(request, f'User {username} deleted successfully.')
            except User.DoesNotExist:
                messages.error(request, 'User not found.')
            except Exception as e:
                messages.error(request, f'Failed to delete user: {str(e)}')
        
        elif action == 'save_user':
            user_id = request.POST.get('user_id')
            username = request.POST.get('username')
            email = request.POST.get('email')
            password = request.POST.get('password')
            
            try:
                if user_id:
                    user = User.objects.get(id=user_id)
                    if user.is_superuser and not request.user.is_superuser:
                        messages.error(request, 'Only a Super Admin can modify Super Admin accounts.')
                        return redirect('admin_panel')
                    user.username = username
                    user.email = email
                    if password:
                        user.set_password(password)
                    user.save()
                    UserProfile.objects.get_or_create(user=user)
                    messages.success(request, 'User updated successfully.')
                else:
                    if User.objects.filter(username=username).exists():
                        messages.error(request, 'Username already exists.')
                    else:
                        user = User.objects.create_user(username=username, email=email, password=password)
                        profile = UserProfile.objects.create(user=user)
                        messages.success(request, 'User added successfully.')
            except Exception as e:
                messages.error(request, f'Failed to save user: {str(e)}')
        
        elif action == 'save_package':
            package_id = request.POST.get('package_id')
            name = request.POST.get('name')
            package_type = request.POST.get('package_type')
            download_speed = request.POST.get('download_speed')
            upload_speed = request.POST.get('upload_speed')
            price = request.POST.get('price')
            data_limit = request.POST.get('data_limit')
            features = request.POST.get('features')
            is_popular = request.POST.get('is_popular') == 'on'
            
            try:
                if package_id:
                    package = Package.objects.get(id=package_id)
                    package.name = name
                    package.package_type = package_type
                    package.download_speed = download_speed
                    package.upload_speed = upload_speed
                    package.price = price
                    package.data_limit = data_limit
                    package.features = features
                    package.is_popular = is_popular
                    package.save()
                    messages.success(request, 'Package updated successfully.')
                else:
                    Package.objects.create(
                        name=name,
                        package_type=package_type,
                        download_speed=download_speed,
                        upload_speed=upload_speed,
                        price=price,
                        data_limit=data_limit,
                        features=features,
                        is_popular=is_popular
                    )
                    messages.success(request, 'Package added successfully.')
            except Exception as e:
                messages.error(request, f'Failed to save package: {str(e)}')
        
        elif action == 'delete_package':
            try:
                package_id = request.POST.get('package_id')
                Package.objects.get(id=package_id).delete()
                messages.success(request, 'Package deleted successfully.')
            except Package.DoesNotExist:
                messages.error(request, 'Package not found.')

        elif action == 'delete_all_messages':
            ContactMessage.objects.all().delete()
            messages.success(request, "All contact messages have been deleted.")
            return redirect("admin_panel")
        
        elif action == 'send_reply':
            message_id = request.POST.get('message_id')
            reply_text = request.POST.get('reply_text')
            try:
                message = ContactMessage.objects.get(id=message_id)
                if not reply_text:
                    messages.error(request, 'Reply text cannot be empty.')
                else:
                    subject = f"Re: {message.subject}"
                    from_email = settings.DEFAULT_FROM_EMAIL
                    recipient_list = [message.email]
                    try:
                        send_mail(
                            subject=subject,
                            message=reply_text,
                            from_email=from_email,
                            recipient_list=recipient_list,
                            fail_silently=False,
                        )
                        message.reply_sent = True
                        message.save()
                        messages.success(request, f'Reply sent successfully to {message.email}.')
                    except Exception as e:
                        messages.error(request, f'Failed to send reply: {str(e)}')
            except ContactMessage.DoesNotExist:
                messages.error(request, 'Message not found.')
            return redirect('admin_panel')
        
        elif action == 'add_carousel':
            if request.user.is_authenticated and request.user.is_staff:
                if CarouselImage.objects.count() >= 5:
                    messages.error(request, 'Maximum 5 carousel images allowed. Please delete an existing image to upload a new one.')
                    return redirect('admin_panel')
                form = ImageUploadForm(request.POST, request.FILES)
                if form.is_valid():
                    try:
                        carousel_image = form.save(commit=False)
                        carousel_image.uploaded_by = request.user
                        if carousel_image.image.size > 5 * 1024 * 1024:
                            messages.error(request, 'Image file size exceeds 5MB limit.')
                        else:
                            carousel_image.save()
                            messages.success(request, 'Carousel image added successfully.')
                    except Exception as e:
                        messages.error(request, f'Failed to save image: {str(e)}')
                else:
                    for field, errors in form.errors.items():
                        for error in errors:
                            messages.error(request, f'Error in {field}: {error}')
                return redirect('admin_panel')
        
        elif action == 'edit_carousel':
            if request.user.is_authenticated and request.user.is_staff:
                carousel_id = request.POST.get('carousel_id')
                try:
                    carousel_image = CarouselImage.objects.get(id=carousel_id)
                    form = ImageUploadForm(request.POST, request.FILES, instance=carousel_image)
                    if form.is_valid():
                        if 'image' in request.FILES and request.FILES['image'].size > 5 * 1024 * 1024:
                            messages.error(request, 'Image file size exceeds 5MB limit.')
                        else:
                            form.save()
                            messages.success(request, 'Carousel image updated successfully.')
                    else:
                        for field, errors in form.errors.items():
                            for error in errors:
                                messages.error(request, f'Error in {field}: {error}')
                except CarouselImage.DoesNotExist:
                    messages.error(request, 'Carousel image not found.')
                return redirect('admin_panel')
        
        elif action == 'delete_carousel':
            if request.user.is_authenticated and request.user.is_staff:
                carousel_id = request.POST.get('carousel_id')
                try:
                    carousel_image = CarouselImage.objects.get(id=carousel_id)
                    if carousel_image.image:
                        carousel_image.image.delete(save=False)
                    carousel_image.delete()
                    messages.success(request, 'Carousel image deleted successfully.')
                except CarouselImage.DoesNotExist:
                    messages.error(request, 'Carousel image not found.')
                return redirect('admin_panel')
        elif action == 'delete_all_speed_tests':
                SpeedTestResult.objects.all().delete()
                messages.success(request, 'All speed test results have been deleted.')
                return redirect('admin_panel')
        elif action == 'add_branch':
            if request.user.is_authenticated and request.user.is_staff:
                form = BranchForm(request.POST)
                if form.is_valid():
                    form.save()
                    messages.success(request, 'Branch added successfully.')
                else:
                    for field, errors in form.errors.items():
                        for error in errors:
                            messages.error(request, f'Error in {field}: {error}')
                return redirect('admin_panel')
        
        elif action == 'edit_branch':
            if request.user.is_authenticated and request.user.is_staff:
                branch_id = request.POST.get('branch_id')
                try:
                    branch = Branch.objects.get(id=branch_id)
                    form = BranchForm(request.POST, instance=branch)
                    if form.is_valid():
                        form.save()
                        messages.success(request, 'Branch updated successfully.')
                    else:
                        for field, errors in form.errors.items():
                            for error in errors:
                                messages.error(request, f'Error in {field}: {error}')
                except Branch.DoesNotExist:
                    messages.error(request, 'Branch not found.')
                return redirect('admin_panel')
        
        elif action == 'delete_branch':
            if request.user.is_authenticated and request.user.is_staff:
                branch_id = request.POST.get('branch_id')
                try:
                    Branch.objects.get(id=branch_id).delete()
                    messages.success(request, 'Branch deleted successfully.')
                except Branch.DoesNotExist:
                    messages.error(request, 'Branch not found.')
                return redirect('admin_panel')
        elif action == 'save_news':
            news_id = request.POST.get('news_id')
            message = request.POST.get('message')
            if news_id:
                news = NewsTicker.objects.get(id=news_id)
                news.message = message
                news.save()
                messages.success(request, 'News updated!')
            else:
                NewsTicker.objects.create(message=message)
                messages.success(request, 'News added!')
                return redirect('admin_panel')
        elif action == 'delete_news':
            news_id = request.POST.get('news_id')
            NewsTicker.objects.filter(id=news_id).delete()
            messages.success(request, 'News deleted!')
            return redirect('admin_panel')
        
        elif action == 'add_footer_location':
            if request.user.is_authenticated and request.user.is_staff:
                form = FooterLocationForm(request.POST)
                if form.is_valid():
                    form.save()
                    messages.success(request, 'Footer location added successfully.')
                else:
                    for field, errors in form.errors.items():
                        for error in errors:
                            messages.error(request, f'Error in {field}: {error}')
                return redirect('admin_panel')
        
        elif action == 'edit_footer_location':
            if request.user.is_authenticated and request.user.is_staff:
                location_id = request.POST.get('location_id')
                try:
                    location = FooterLocation.objects.get(id=location_id)
                    form = FooterLocationForm(request.POST, instance=location)
                    if form.is_valid():
                        form.save()
                        messages.success(request, 'Footer location updated successfully.')
                    else:
                        for field, errors in form.errors.items():
                            for error in errors:
                                messages.error(request, f'Error in {field}: {error}')
                except FooterLocation.DoesNotExist:
                    messages.error(request, 'Footer location not found.')
                return redirect('admin_panel')
        
        elif action == 'delete_footer_location':
            if request.user.is_authenticated and request.user.is_staff:
                location_id = request.POST.get('location_id')
                try:
                    FooterLocation.objects.get(id=location_id).delete()
                    messages.success(request, 'Footer location deleted successfully.')
                except FooterLocation.DoesNotExist:
                    messages.error(request, 'Footer location not found.')
                return redirect('admin_panel')
 
        return redirect('admin_panel')
 
    users = User.objects.all()
    all_packages = Package.objects.all()
    news_items = NewsTicker.objects.all()
    messages_list = ContactMessage.objects.all()
    business_requests = BusinessQuoteRequest.objects.all()
    speed_test_results = SpeedTestResult.objects.select_related('user').order_by('-timestamp')
    carousel_images = CarouselImage.objects.select_related('uploaded_by').order_by('-created_at')
    footer_locations = FooterLocation.objects.all().order_by('-created_at')
    branches = Branch.objects.all().order_by('-created_at')
    image_upload_form = ImageUploadForm()
    footer_location_form = FooterLocationForm()
    branch_form = BranchForm()
    return render(request, 'admin_panel.html', {
        'users': users,
        'all_packages': all_packages,
        'messages': messages_list,
        'news_ticker': news_items,
        'business_requests': business_requests,
        'speed_test_results': speed_test_results,
        'carousel_images': carousel_images,
        'footer_locations': footer_locations,
        'branches': branches,
        'image_upload_form': image_upload_form,
        'footer_location_form': footer_location_form,
        'branch_form': branch_form
    })

def admin_dashboard(request):#admin_dashboard feature
    login_form = AdminLoginForm()
    registration_form = AdminRegistrationForm()
    # image_upload_form = ImageUploadForm()
    branch_form = BranchForm()

    if request.method == 'POST':
        action = request.POST.get('action')
        
        if action == 'login':
            login_form = AdminLoginForm(request.POST)
            if login_form.is_valid():
                username = login_form.cleaned_data['username']
                password = login_form.cleaned_data['password']
                user = authenticate(request, username=username, password=password)
                if user is not None:
                    if user.is_staff:
                        login(request, user)
                        messages.success(request, 'Logged in successfully.')
                    else:
                        messages.error(request, 'You must be an admin to access this dashboard.')
                else:
                    messages.error(request, 'Invalid username or password.')
                return redirect('dashboard')
        
        elif action == 'logout':
            logout(request)
            messages.success(request, 'Logged out successfully.')
            return redirect('home')
        
        # elif action == 'register':
        #     registration_form = AdminRegistrationForm(request.POST)
        #     if registration_form.is_valid():
        #         username = registration_form.cleaned_data['username']
        #         email = registration_form.cleaned_data['email']
        #         password = registration_form.cleaned_data['password']
        #         if User.objects.filter(username=username).exists():
        #             messages.error(request, 'Username already exists.')
        #         elif User.objects.filter(email=email).exists():
        #             messages.error(request, 'Email already exists.')
        #         else:
        #             user = User.objects.create_user(
        #                 username=username,
        #                 email=email,
        #                 password=password,
        #                 # is_staff=True,
        #                 # is_active=True
        #             )
        #             UserProfile.objects.create(user=user)
        #             messages.success(request, 'Admin account created successfully. Please log in.')
        #             return redirect('dashboard')
        
        # elif action == 'upload_image':
        #     if request.user.is_authenticated and request.user.is_staff:
        #         # image_upload_form = ImageUploadForm(request.POST, request.FILES)
        #         if image_upload_form.is_valid():
        #             image = image_upload_form.save(commit=False)
        #             image.uploaded_by = request.user
        #             image.save()
        #             messages.success(request, 'Image uploaded successfully.')
        #             return redirect('dashboard')
        #         else:
        #             messages.error(request, 'Failed to upload image. Please check the form.')
        #     else:
        #         messages.error(request, 'You must be an admin to upload images.')
        
        elif action == 'save_branch':
            if request.user.is_authenticated and request.user.is_staff:
                branch_id = request.POST.get('branch_id')
                branch_form = BranchForm(request.POST)
                if branch_form.is_valid():
                    if branch_id:
                        branch = Branch.objects.get(id=branch_id)
                        branch_form = BranchForm(request.POST, instance=branch)
                        branch_form.save()
                        messages.success(request, 'Branch updated successfully.')
                    else:
                        branch_form.save()
                        messages.success(request, 'Branch added successfully.')
                    return redirect('dashboard')
                else:
                    messages.error(request, 'Failed to save branch. Please check the form.')
            else:
                messages.error(request, 'You must be an admin to manage branches.')
        
        elif action == 'delete_branch':
            if request.user.is_authenticated and request.user.is_staff:
                branch_id = request.POST.get('branch_id')
                Branch.objects.get(id=branch_id).delete()
                messages.success(request, 'Branch deleted successfully.')
                return redirect('dashboard')
            else:
                messages.error(request, 'You must be an admin to delete branches.')
        
        return redirect('dashboard')

    context = {
        'login_form': login_form,
        'registration_form': registration_form,
        # 'image_upload_form': image_upload_form,
        'branch_form': branch_form,
    }

    if request.user.is_authenticated and request.user.is_staff:
        user_stats = User.objects.aggregate(
            total=Count('id'),
            active=Count('id', filter=Q(is_active=True)),
        )
        users_with_packages = UserProfile.objects.filter(package__isnull=False).count()
        pkg_stats = Package.objects.aggregate(
            total=Count('id'),
            residential=Count('id', filter=Q(package_type='residential')),
            business=Count('id', filter=Q(package_type='business')),
        )
        recent_messages = ContactMessage.objects.order_by('-created_at')[:2]
        recent_business_requests = BusinessQuoteRequest.objects.order_by('-created_at')[:2]
        recent_speed_tests = SpeedTestResult.objects.select_related('user').order_by('-timestamp')[:2]
        speed_stats = SpeedTestResult.objects.aggregate(
            total=Count('id'),
            avg_download=Avg('download_speed'),
            avg_upload=Avg('upload_speed'),
            avg_latency=Avg('latency'),
        )
        today = timezone.now().date()
        start_day = today - timedelta(days=6)
        daily_rows = (
            SpeedTestResult.objects
            .filter(timestamp__date__gte=start_day, timestamp__date__lte=today)
            .annotate(day=TruncDate('timestamp'))
            .values('day')
            .annotate(avg_download=Avg('download_speed'))
        )
        daily_map = {row['day']: round(row['avg_download'] or 0, 2) for row in daily_rows}
        chart_labels = []
        chart_data = []
        for i in range(6, -1, -1):
            day = today - timedelta(days=i)
            chart_labels.append(day.strftime('%Y-%m-%d'))
            chart_data.append(daily_map.get(day, 0))

        context.update({
            'total_users': user_stats['total'],
            'active_users': user_stats['active'],
            'users_with_packages': users_with_packages,
            'total_packages': pkg_stats['total'],
            'residential_packages': pkg_stats['residential'],
            'business_packages': pkg_stats['business'],
            'recent_messages': recent_messages,
            'recent_business_requests': recent_business_requests,
            'recent_speed_tests': recent_speed_tests,
            'speed_tests_total': speed_stats['total'],
            'avg_download_speed': round(speed_stats['avg_download'] or 0, 2),
            'avg_upload_speed': round(speed_stats['avg_upload'] or 0, 2),
            'avg_latency': round(speed_stats['avg_latency'] or 0, 2),
            'chart_labels': chart_labels,
            'chart_data': chart_data,
        })

    return render(request, 'admin_dashboard.html', context)

def custom_404_view(request, exception=None):
        context = {
        'request_path': request.path,
    }
        return render(request, '404.html', context, status=404)

def speed_test_view(request):
    return render(request, 'speed_test.html')

def faq(request):
    return render(request, 'faq.html')

@csrf_exempt
def speedtest_ping(request):
    response = JsonResponse({'success': True, 'ts': str(timezone.now().timestamp())})
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response

def speedtest_download(request):
    from django.http import StreamingHttpResponse
    import os
    size = 10 * 1024 * 1024  # 10 MB for better accuracy
    chunk_size = 256 * 1024  # 256 KB chunks — large enough for real throughput measurement

    def generate_data():
        total_sent = 0
        while total_sent < size:
            remaining = size - total_sent
            this_chunk = min(chunk_size, remaining)
            yield os.urandom(this_chunk)
            total_sent += this_chunk

    response = StreamingHttpResponse(generate_data(), content_type='application/octet-stream')
    response['Content-Length'] = size
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'  # Disable Nginx buffering if behind a proxy
    return response

@csrf_exempt
def speedtest_upload(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)

    # Consume the upload stream in chunks so the server doesn't reset the TCP
    # connection mid-upload and so Django's DATA_UPLOAD_MAX_MEMORY_SIZE isn't hit.
    received = 0
    chunk_size = 64 * 1024
    while True:
        chunk = request.read(chunk_size)
        if not chunk:
            break
        received += len(chunk)
        if received > MAX_SPEEDTEST_UPLOAD_BYTES:
            return JsonResponse({'success': False, 'error': 'Payload too large'}, status=413)

    return JsonResponse({'success': True, 'received': received})

@csrf_exempt
def speedtest_save(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)
    import json
    try:
        data = json.loads(request.body)
        download = float(data.get('download', 0))
        upload   = float(data.get('upload', 0))
        ping     = float(data.get('ping', 0))
        if not all(math.isfinite(v) and v >= 0 for v in (download, upload, ping)):
            return JsonResponse({'success': False, 'error': 'Invalid measurement values'}, status=400)
        client_ip = get_client_ip(request)
        user = request.user if request.user.is_authenticated else None
        
        # Try to retrieve geolocation from cache or API
        try:
            geo = fetch_geo_for_ip(client_ip)
        except Exception as geo_err:
            logger.warning(f'Geo lookup failed during speedtest_save for {client_ip}: {geo_err}')
            geo = None
        country = geo.get('country') if geo else None
        city = geo.get('city') if geo else None
        isp = geo.get('isp') if geo else None

        SpeedTestResult.objects.create(
            user=user,
            download_speed=download,
            upload_speed=upload,
            latency=ping,
            ip_address=client_ip,
            country=country,
            city=city,
            isp=isp,
        )
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

#Creator by Mahadin Hasan
