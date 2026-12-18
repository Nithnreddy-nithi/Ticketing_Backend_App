"""Shared, non-domain plumbing for the ticketing services.

Rule of thumb for what may live here: code that every service needs, that has
no knowledge of any service's domain model, and whose behaviour must be
identical everywhere (error shape, request-id header, health contract).
Domain logic never goes here.
"""

__version__ = "0.1.0"
