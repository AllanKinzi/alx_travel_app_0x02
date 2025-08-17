import os
import uuid
import requests
from decimal import Decimal, InvalidOperation

from django.urls import reverse
from django.conf import settings
from django.utils.http import urlencode

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Payment


CHAPA_BASE_URL = "https://api.chapa.co/v1"


def _chapa_headers():
    secret = os.getenv("CHAPA_SECRET_KEY") or getattr(settings, "CHAPA_SECRET_KEY", None)
    if not secret:
        raise RuntimeError("CHAPA_SECRET_KEY is not configured in env/settings.")
    return {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


class InitiatePaymentView(APIView):
    """
    POST /api/payments/initiate
    Body:
      {
        "booking_reference": "BK-12345",
        "amount": "1500.00",
        "currency": "ETB",           # optional, default ETB
        "email": "user@example.com",
        "name": "John Doe",          # optional
        "return_url": "https://your-frontend/success",  # optional
        "callback_url": "https://your-backend/api/payments/verify-callback"  # optional
      }
    Response:
      { "tx_ref": "...", "checkout_url": "https://..." }
    """
    permission_classes = [permissions.AllowAny]  # tighten if needed

    def post(self, request):
        data = request.data
        for key in ("booking_reference", "amount", "email"):
            if key not in data:
                return Response(
                    {"detail": f"'{key}' is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        booking_reference = str(data["booking_reference"]).strip()
        email = str(data["email"]).strip()
        name = str(data.get("name") or "").strip()
        currency = (data.get("currency") or "ETB").upper()

        # Generate a unique tx_ref per attempt
        tx_ref = f"{booking_reference}-{uuid.uuid4().hex[:10]}"

        # Validate amount
        try:
            amount = Decimal(str(data["amount"]))
            if amount <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Response(
                {"detail": "Invalid 'amount'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Build callback URL (server-side verification endpoint)
        # If caller provides one, use it; otherwise use our verify endpoint
        if data.get("callback_url"):
            callback_url = str(data["callback_url"])
        else:
            callback_url = request.build_absolute_uri(
                reverse("payments:verify-payment", kwargs={"tx_ref": tx_ref})
            )

        # Optional return_url (where to redirect users after payment)
        return_url = data.get("return_url") or request.build_absolute_uri("/payments/thanks")

        payload = {
            "amount": str(amount),
            "currency": currency,
            "email": email,
            "first_name": name.split(" ")[0] if name else "",
            "last_name": " ".join(name.split(" ")[1:]) if name and len(name.split()) > 1 else "",
            "tx_ref": tx_ref,
            "callback_url": callback_url,
            "return_url": return_url,
            "customization": {
                "title": "Travel Booking",
                "description": f"Payment for booking {booking_reference}",
            },
        }

        try:
            resp = requests.post(
                f"{CHAPA_BASE_URL}/transaction/initialize",
                json=payload,
                headers=_chapa_headers(),
                timeout=20,
            )
            init_json = resp.json()
        except Exception as exc:
            return Response(
                {"detail": f"Failed to reach Chapa: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if resp.status_code != 200 or init_json.get("status") != "success":
            return Response(
                {"detail": "Chapa initialization failed", "chapa": init_json},
                status=status.HTTP_400_BAD_REQUEST,
            )

        checkout_url = init_json.get("data", {}).get("checkout_url")

        payment = Payment.objects.create(
            booking_reference=booking_reference,
            amount=amount,
            currency=currency,
            customer_email=email,
            customer_name=name,
            tx_ref=tx_ref,
            checkout_url=checkout_url,
            status=Payment.Status.PENDING,
            raw_initialize_response=init_json,
        )

        return Response(
            {"tx_ref": payment.tx_ref, "checkout_url": payment.checkout_url},
            status=status.HTTP_201_CREATED,
        )


class VerifyPaymentView(APIView):
    """
    GET /api/payments/verify/<tx_ref>/
    Verifies the transaction with Chapa & updates DB.
    """
    permission_classes = [permissions.AllowAny]  # can be public since tx_ref is random

    def get(self, request, tx_ref):
        # Find the payment
        try:
            payment = Payment.objects.get(tx_ref=tx_ref)
        except Payment.DoesNotExist:
            return Response(
                {"detail": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            resp = requests.get(
                f"{CHAPA_BASE_URL}/transaction/verify/{tx_ref}",
                headers=_chapa_headers(),
                timeout=20,
            )
            verify_json = resp.json()
        except Exception as exc:
            return Response(
                {"detail": f"Failed to reach Chapa: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # Expected success shape: { "status": "success", "data": {"status": "success", ...}}
        chapa_overall = verify_json.get("status")
        chapa_tx_status = (verify_json.get("data") or {}).get("status")

        if resp.status_code == 200 and chapa_overall == "success" and chapa_tx_status == "success":
            payment.mark_completed(raw=verify_json)

            # Optional: trigger Celery task (if you have it set up)
            # from .tasks import send_payment_confirmation
            # send_payment_confirmation.delay(payment.id)

            return Response(
                {
                    "tx_ref": payment.tx_ref,
                    "status": payment.status,
                    "message": "Payment verified successfully.",
                },
                status=status.HTTP_200_OK,
            )

        # Failed or pending
        payment.mark_failed(raw=verify_json)
        return Response(
            {
                "tx_ref": payment.tx_ref,
                "status": payment.status,
                "message": "Payment not successful.",
                "chapa": verify_json,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
