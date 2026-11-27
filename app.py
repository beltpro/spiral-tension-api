import base64
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html import escape as html_escape

import psycopg2

from flask import Flask, request, jsonify
from flask_cors import CORS
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import hmac

app = Flask(__name__)

# Maximum request size (protects the technical-question form with photos).
# Calculator requests are tiny JSON bodies and are not affected.
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024  # 12 MB

# ==========================================================
# CLIENT ACCESS CONTROL
#
# Set BELTPRO_CLIENT_ACCESS_CODE in Render Environment.
# The actual client code is never stored in the website HTML,
# JavaScript, or this source file.
# ==========================================================

CLIENT_ACCESS_MAX_AGE = 60 * 60 * 24  # 1 day


def _client_access_code():
    return os.environ.get("BELTPRO_CLIENT_ACCESS_CODE", "")


def _client_access_serializer():
    access_code = _client_access_code()

    if not access_code:
        raise RuntimeError(
            "BELTPRO_CLIENT_ACCESS_CODE environment variable is not configured."
        )

    # The signing secret is derived server-side from the environment value.
    # This keeps issued access tokens tamper-resistant without exposing the
    # client code in public frontend files.
    return URLSafeTimedSerializer(
        access_code + ":beltpro-client-access-v1",
        salt="beltpro-client-access"
    )


@app.route("/client-access/validate", methods=["POST"])
def validate_client_access():
    expected_code = _client_access_code()

    if not expected_code:
        return jsonify({
            "ok": False,
            "error": "Client access is not configured on the server."
        }), 503

    data = request.get_json(silent=True) or {}
    submitted_code = str(data.get("code", ""))

    if not hmac.compare_digest(submitted_code, expected_code):
        return jsonify({
            "ok": False,
            "error": "Invalid client access code."
        }), 401

    token = _client_access_serializer().dumps({
        "access": "beltpro-client"
    })

    return jsonify({
        "ok": True,
        "token": token,
        "expires_in": CLIENT_ACCESS_MAX_AGE
    })


@app.route("/client-access/check", methods=["POST"])
def check_client_access():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", ""))

    if not token:
        return jsonify({"ok": False}), 401

    try:
        payload = _client_access_serializer().loads(
            token,
            max_age=CLIENT_ACCESS_MAX_AGE
        )
    except (BadSignature, SignatureExpired, RuntimeError):
        return jsonify({"ok": False}), 401

    if payload.get("access") != "beltpro-client":
        return jsonify({"ok": False}), 401

    return jsonify({"ok": True})


# ==========================================================
# CALCULATOR AVAILABILITY SWITCHES
#
# True  = calculator works normally
# False = calculator API is temporarily disabled
#
# Change only the True/False value and redeploy on Render.
# ==========================================================

CALCULATOR_STATUS = {
    "spiral-tension": True,
    "cycles": True,
    "cb5-air-pressure": True,
    "max-allowable-tension": True,
    "belt-weight-packing": True,
    "stacker-drive-ratio": True,
    "belt-sprocket-conversion": True,
    "oven-band-force": True,
    "belt-turn-ratio": True,
    "side-drive-sizing": True,
    "spiral-drive-motor-sizing": True,
    "cage-chain-sizing": True,
    "oven-furnace-belt-tension": True,
}


# Connect each API route to its calculator switch.
# Some calculators use more than one route, so those routes
# intentionally share the same switch.
CALCULATOR_ROUTE_MAP = {
    "/calculate": "spiral-tension",
    "/cycles": "cycles",
    "/air-pressure": "cb5-air-pressure",

    "/belt-types": "max-allowable-tension",
    "/pitches": "max-allowable-tension",
    "/max-tension": "max-allowable-tension",

    "/belt-weight-options": "belt-weight-packing",
    "/belt-weight-packing": "belt-weight-packing",

    "/stacker-drive-ratio": "stacker-drive-ratio",
    "/belt-sprocket-conversion": "belt-sprocket-conversion",
    "/oven-band-force": "oven-band-force",
    "/turn-ratio": "belt-turn-ratio",
    "/side-drive-sizing": "side-drive-sizing",
    "/spiral-drive-motor-sizing": "spiral-drive-motor-sizing",
    "/cage-chain-sizing": "cage-chain-sizing",
    "/oven-furnace-belt-tension": "oven-furnace-belt-tension",
}


@app.before_request
def check_calculator_availability():
    """
    Stops only the selected calculator while allowing all other
    calculators and the Render status route to work normally.
    """

    # Allow browser CORS preflight requests to complete normally.
    if request.method == "OPTIONS":
        return None

    calculator_name = CALCULATOR_ROUTE_MAP.get(request.path)

    if (
        calculator_name is not None
        and not CALCULATOR_STATUS.get(calculator_name, True)
    ):
        return jsonify({
            "maintenance": True,
            "calculator": calculator_name,
            "error": (
                "This calculator is temporarily unavailable "
                "while improvements are being implemented."
            ),
            "message": (
                "This calculator is temporarily unavailable "
                "while improvements are being implemented."
            ),
        }), 503

    return None


def get_db_connection():
    """
    Opens a PostgreSQL connection using DATABASE_URL.

    This function is ONLY called by the Max Allowable
    Tension calculator, so if the database is unavailable,
    the other calculators continue working.
    """

    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable not configured.")

    return psycopg2.connect(database_url)

BELT_DATA = [
    ("Omni Grid-Omni Pro-Posidrive", 0.75, 150),
    ("Omni Grid-Omni Pro-Posidrive", 1.08, 200),
    ("Omni Grid-Omni Pro-Posidrive", 1.20, 400),
    ("Omni Grid-Omni Pro-Posidrive", 1.50, 400),

    ("Omni Flex", 1.08, 300),
    ("Omni Flex", 1.20, 500),

    ("Advantage", 0.75, 150),
    ("Advantage", 1.20, 200),
    ("Advantage", 2.00, 300),

    ("Reduced radius Omni Grid", 1.08, 150),

    ("Small radius Omni Grid", 0.75, 150),
    ("Small radius Omni Grid", 1.08, 150),

    ("Small radius Heavy Duty Omni Grid", 1.50, 400),

    ("Super small radius", 1.08, 150),

    ("Small radius Omni Flex", 1.08, 300),

    ("Space saver", 1.08, 150),
]


def initialize_belt_database():
    """
    Creates and populates the allowable-tension table when required.

    This function is called only by the new database routes.
    It is never called by the existing engineering calculators.
    """

    connection = None

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS belt_allowable_tension (
                    id SERIAL PRIMARY KEY,
                    belt_type VARCHAR(150) NOT NULL,
                    pitch NUMERIC(8, 3) NOT NULL,
                    allowable_tension INTEGER NOT NULL,
                    UNIQUE (belt_type, pitch)
                );
            """)

            cursor.executemany("""
                INSERT INTO belt_allowable_tension (
                    belt_type,
                    pitch,
                    allowable_tension
                )
                VALUES (%s, %s, %s)
                ON CONFLICT (belt_type, pitch)
                DO UPDATE SET
                    allowable_tension = EXCLUDED.allowable_tension;
            """, BELT_DATA)

        connection.commit()

    except Exception:
        if connection is not None:
            connection.rollback()

        raise

    finally:
        if connection is not None:
            connection.close()

# Keep this restricted to your actual site domain.
CORS(app, resources={
    r"/calculate": {"origins": "https://www.beltpro.com.br"},
    r"/cycles": {"origins": "https://www.beltpro.com.br"},
    r"/air-pressure": {"origins": "https://www.beltpro.com.br"},
    r"/belt-types": {"origins": "https://www.beltpro.com.br"},
    r"/pitches": {"origins": "https://www.beltpro.com.br"},
    r"/max-tension": {"origins": "https://www.beltpro.com.br"},
    r"/belt-weight-options": {"origins": "https://www.beltpro.com.br"},
    r"/belt-weight-packing": {"origins": "https://www.beltpro.com.br"},
    r"/stacker-drive-ratio": {"origins": "https://www.beltpro.com.br"},
    r"/belt-sprocket-conversion": {"origins": "https://www.beltpro.com.br"},
    r"/oven-band-force": {"origins": "https://www.beltpro.com.br"},
    r"/turn-ratio": {"origins": "https://www.beltpro.com.br"},
    r"/side-drive-sizing": {"origins": "https://www.beltpro.com.br"},
    r"/spiral-drive-motor-sizing": {"origins": "https://www.beltpro.com.br"},
    r"/cage-chain-sizing": {"origins": "https://www.beltpro.com.br"},
    r"/oven-furnace-belt-tension": {"origins": "https://www.beltpro.com.br"},
    r"/client-access/validate": {"origins": ["https://www.beltpro.com.br", "https://beltpro.com.br"]},
    r"/client-access/check": {"origins": ["https://www.beltpro.com.br", "https://beltpro.com.br"]},
    r"/technical-question": {"origins": ["https://www.beltpro.com.br", "https://beltpro.com.br"]},
})


class SpiralCalculator:
    @staticmethod
    def calculate(width, belt_weight, belt_pitch, product_weight,
                  bed_mu, edge_mu, inside_radius, cage_diameter,
                  tiers, tier_pitch, overdrive, initial_tension,
                  sprocket_teeth, direction):

        q = belt_weight + product_weight

        if overdrive <= bed_mu:
            raise ValueError(
                f"Overdrive ({overdrive}) must be greater than Bed Friction ({bed_mu}). "
                f"Values at or below Bed Friction make the Overdrive Correction formula "
                f"invalid and produce unrealistic tension results."
            )

        llti = (cage_diameter + 2 * width) * math.pi
        liti = math.sqrt(llti**2 + tier_pitch**2)

        p = (tier_pitch / 12.0) / (2 * math.pi * (2 * width + cage_diameter) / 24.0)

        if overdrive > 0:
            odc = (1 - bed_mu / overdrive) / math.sqrt(1 + (1 / overdrive) ** 2)
        else:
            odc = 1.0

        theta = tiers * 2 * math.pi

        A = odc * math.exp(edge_mu * theta)

        if abs(edge_mu) < 1e-9:
            B = theta
        else:
            B = (A - 1) / (odc * edge_mu)

        if direction == "Upward":
            k = bed_mu + p
        elif direction == "Downward":
            k = bed_mu - p
        else:
            k = bed_mu

        load_term = ((width + inside_radius) / 12.0) * q * k

        spiral_exit = (initial_tension + load_term * B) / A

        spiral_length = tiers * math.sqrt(
            (math.pi * (cage_diameter + 2 * width))**2 +
            tier_pitch**2
        ) / 12.0

        pitch_radius = sprocket_teeth * belt_pitch / (2 * math.pi)
        drive_torque = spiral_exit * pitch_radius

        return {
            "Spiral Exit Tension": spiral_exit,
            "Total Belt Length": spiral_length,
            "Drive Torque": drive_torque,
        }


REQUIRED_FIELDS = [
    "width", "belt_weight", "belt_pitch", "product_weight",
    "bed_mu", "edge_mu", "inside_radius", "cage_diameter",
    "tiers", "tier_pitch", "overdrive", "initial_tension",
    "sprocket_teeth", "direction",
]


class BeltCyclesCalculator:
    @staticmethod
    def calculate(straight_through, infeed_length, outfeed_length, tiers,
                  belt_width, tension_link, cage_radius, belt_speed,
                  hours_per_day, days_per_week):

        if tension_link <= 0:
            raise ValueError("Tension Link Location must be greater than 0.")
        if belt_speed <= 0:
            raise ValueError("Belt Speed must be greater than 0.")

        turn_ratio = cage_radius / tension_link

        active_belt_length = infeed_length + outfeed_length + (
            2 * math.pi * ((tension_link + cage_radius) / 12.0) * tiers
        )

        dwell_time = active_belt_length / belt_speed

        if dwell_time <= 0:
            raise ValueError("Calculated dwell time must be greater than 0.")

        if straight_through.strip().lower() == "n":
            cycles_per_hour = 2 * 60 / dwell_time
        else:
            cycles_per_hour = 60 / dwell_time

        cycles_per_day = cycles_per_hour * hours_per_day
        cycles_per_week = days_per_week * cycles_per_day
        cycles_per_year = cycles_per_week * 52

        if cycles_per_year <= 0:
            raise ValueError("Calculated fatigue cycles per year must be greater than 0.")

        years_to_100k = 100000 / cycles_per_year
        months_to_100k = int(years_to_100k * 12)

        return {
            "Turn Ratio": turn_ratio,
            "Active Belt Length": active_belt_length,
            "Dwell Time": dwell_time,
            "Fatigue Cycles Per Hour": cycles_per_hour,
            "Fatigue Cycles Per Day": cycles_per_day,
            "Fatigue Cycles Per Week": cycles_per_week,
            "Fatigue Cycles Per Year": cycles_per_year,
            "Years To 100000 Cycles": years_to_100k,
            "Months To 100000 Cycles": months_to_100k,
        }


CYCLES_REQUIRED_FIELDS = [
    "straight_through", "infeed_length", "outfeed_length", "tiers",
    "belt_width", "tension_link", "cage_radius", "belt_speed",
    "hours_per_day", "days_per_week",
]


class AirPressureCalculator:
    @staticmethod
    def cylinder_area(
        num_cylinders,
        cylinder_diameter,
        piston_diameter
    ):
        if num_cylinders <= 0:
            raise ValueError(
                "Number of cylinders must be greater than 0."
            )

        if cylinder_diameter <= 0:
            raise ValueError(
                "Cylinder diameter must be greater than 0."
            )

        if piston_diameter < 0:
            raise ValueError(
                "Piston diameter cannot be negative."
            )

        if cylinder_diameter <= piston_diameter:
            raise ValueError(
                "Air Cylinder Diameter must be greater than "
                "Piston Diameter."
            )

        area_per_cylinder = (
            math.pi * (cylinder_diameter / 2) ** 2
            - math.pi * (piston_diameter / 2) ** 2
        )

        total_area = area_per_cylinder * num_cylinders

        if total_area <= 0:
            raise ValueError(
                "Total cylinder area must be greater than 0."
            )

        return area_per_cylinder, total_area

    @staticmethod
    def belt_weight(belt_width):
        if belt_width <= 0:
            raise ValueError(
                "Belt width must be greater than 0."
            )

        return 4.2 * (belt_width / 12.0)

    @staticmethod
    def calculate_pressure(
        belt_width,
        num_cylinders,
        cylinder_diameter,
        piston_diameter,
        woven_belt
    ):
        area_per_cylinder, total_area = (
            AirPressureCalculator.cylinder_area(
                num_cylinders,
                cylinder_diameter,
                piston_diameter
            )
        )

        if belt_width <= 0:
            raise ValueError(
                "Belt width must be greater than 0."
            )

        required_tension = belt_width * 100

        if woven_belt:
            required_tension *= 2

        calculated_air_pressure = (
            required_tension / total_area
        )

        return {
            "Area Per Cylinder": area_per_cylinder,
            "Total Cylinder Area": total_area,
            "Total Required Take-Up Tension": required_tension,
            "Calculated Air Pressure Setting":
                calculated_air_pressure,
        }

    @staticmethod
    def calculate_sag(
        belt_width,
        num_cylinders,
        cylinder_diameter,
        piston_diameter,
        air_pressure_setting,
        span_sag,
        product_weight
    ):
        area_per_cylinder, total_area = (
            AirPressureCalculator.cylinder_area(
                num_cylinders,
                cylinder_diameter,
                piston_diameter
            )
        )

        belt_weight_per_ft = (
            AirPressureCalculator.belt_weight(belt_width)
        )

        if air_pressure_setting <= 0:
            raise ValueError(
                "Air pressure setting must be greater than 0."
            )

        if span_sag <= 0:
            raise ValueError(
                "Span between supports must be greater than 0."
            )

        if product_weight < 0:
            raise ValueError(
                "Product weight cannot be negative."
            )

        deflection = (
            (belt_weight_per_ft + product_weight)
            * span_sag ** 2
        ) / (
            96
            * air_pressure_setting
            * total_area
        )

        return {
            "Area Per Cylinder": area_per_cylinder,
            "Total Cylinder Area": total_area,
            "Belt Weight Per Linear Foot":
                belt_weight_per_ft,
            "Deflection Between Supports": deflection,
        }

    @staticmethod
    def calculate_pressure_for_sag(
        belt_width,
        num_cylinders,
        cylinder_diameter,
        piston_diameter,
        product_weight,
        deflection_required,
        span_required
    ):
        area_per_cylinder, total_area = (
            AirPressureCalculator.cylinder_area(
                num_cylinders,
                cylinder_diameter,
                piston_diameter
            )
        )

        belt_weight_per_ft = (
            AirPressureCalculator.belt_weight(belt_width)
        )

        if product_weight < 0:
            raise ValueError(
                "Product weight cannot be negative."
            )

        if deflection_required <= 0:
            raise ValueError(
                "Required deflection must be greater than 0."
            )

        if span_required <= 0:
            raise ValueError(
                "Span between supports must be greater than 0."
            )

        required_tension_drive = (
            (belt_weight_per_ft + product_weight)
            * span_required ** 2
        ) / (
            96 * deflection_required
        )

        required_air_pressure = (
            required_tension_drive / total_area
        )

        return {
            "Area Per Cylinder": area_per_cylinder,
            "Total Cylinder Area": total_area,
            "Belt Weight Per Linear Foot":
                belt_weight_per_ft,
            "Required Tension At Drive":
                required_tension_drive,
            "Required Air Pressure":
                required_air_pressure,
        }



@app.route("/calculate", methods=["POST"])
def calculate():
    data = request.get_json(silent=True) or {}

    missing = [f for f in REQUIRED_FIELDS if f not in data]
    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    try:
        result = SpiralCalculator.calculate(
            float(data["width"]),
            float(data["belt_weight"]),
            float(data["belt_pitch"]),
            float(data["product_weight"]),
            float(data["bed_mu"]),
            float(data["edge_mu"]),
            float(data["inside_radius"]),
            float(data["cage_diameter"]),
            float(data["tiers"]),
            float(data["tier_pitch"]),
            float(data["overdrive"]),
            float(data["initial_tension"]),
            float(data["sprocket_teeth"]),
            str(data["direction"]),
        )
    except (ValueError, TypeError) as ex:
        return jsonify({"error": f"Invalid input: {ex}"}), 400

    return jsonify({
        "spiral_exit_tension": round(result["Spiral Exit Tension"]),
        "total_belt_length": round(result["Total Belt Length"]),
        "drive_torque": round(result["Drive Torque"]),
    })


@app.route("/cycles", methods=["POST"])
def cycles():
    data = request.get_json(silent=True) or {}

    missing = [f for f in CYCLES_REQUIRED_FIELDS if f not in data]
    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    try:
        result = BeltCyclesCalculator.calculate(
            str(data["straight_through"]),
            float(data["infeed_length"]),
            float(data["outfeed_length"]),
            float(data["tiers"]),
            float(data["belt_width"]),
            float(data["tension_link"]),
            float(data["cage_radius"]),
            float(data["belt_speed"]),
            float(data["hours_per_day"]),
            float(data["days_per_week"]),
        )
    except (ValueError, TypeError) as ex:
        return jsonify({"error": f"Invalid input: {ex}"}), 400

    return jsonify({
        "turn_ratio": round(result["Turn Ratio"], 2),
        "active_belt_length": round(result["Active Belt Length"]),
        "dwell_time": round(result["Dwell Time"], 2),
        "cycles_per_hour": round(result["Fatigue Cycles Per Hour"], 2),
        "cycles_per_day": round(result["Fatigue Cycles Per Day"]),
        "cycles_per_week": round(result["Fatigue Cycles Per Week"]),
        "cycles_per_year": round(result["Fatigue Cycles Per Year"]),
        "years_to_100000_cycles": round(result["Years To 100000 Cycles"], 1),
        "months_to_100000_cycles": result["Months To 100000 Cycles"],
    })


@app.route("/air-pressure", methods=["POST"])
def air_pressure():
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).strip().lower()

    required_fields_by_action = {
        "calculate_pressure": [
            "belt_width",
            "num_cylinders",
            "cylinder_diameter",
            "piston_diameter",
            "woven_belt",
        ],
        "calculate_sag": [
            "belt_width",
            "num_cylinders",
            "cylinder_diameter",
            "piston_diameter",
            "air_pressure_setting",
            "span_sag",
            "product_weight",
        ],
        "calculate_pressure_for_sag": [
            "belt_width",
            "num_cylinders",
            "cylinder_diameter",
            "piston_diameter",
            "product_weight",
            "deflection_required",
            "span_required",
        ],
    }

    if action not in required_fields_by_action:
        return jsonify({
            "error": (
                "Invalid or missing action. Use calculate_pressure, "
                "calculate_sag, or calculate_pressure_for_sag."
            )
        }), 400

    missing = [
        field
        for field in required_fields_by_action[action]
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        belt_width = float(data["belt_width"])
        num_cylinders = float(data["num_cylinders"])
        cylinder_diameter = float(data["cylinder_diameter"])
        piston_diameter = float(data["piston_diameter"])

        if action == "calculate_pressure":
            woven_value = data["woven_belt"]

            if isinstance(woven_value, bool):
                woven_belt = woven_value
            elif isinstance(woven_value, str):
                normalized = woven_value.strip().lower()
                if normalized in {"true", "1", "yes", "on"}:
                    woven_belt = True
                elif normalized in {"false", "0", "no", "off"}:
                    woven_belt = False
                else:
                    raise ValueError(
                        "woven_belt must be true or false."
                    )
            else:
                woven_belt = bool(woven_value)

            result = AirPressureCalculator.calculate_pressure(
                belt_width=belt_width,
                num_cylinders=num_cylinders,
                cylinder_diameter=cylinder_diameter,
                piston_diameter=piston_diameter,
                woven_belt=woven_belt,
            )

            return jsonify({
                "success": True,
                "action": action,
                "area_per_cylinder": round(
                    result["Area Per Cylinder"], 2
                ),
                "total_cylinder_area": round(
                    result["Total Cylinder Area"], 2
                ),
                "total_required_tension": round(
                    result["Total Required Take-Up Tension"]
                ),
                "calculated_air_pressure": round(
                    result["Calculated Air Pressure Setting"], 1
                ),
            })

        if action == "calculate_sag":
            result = AirPressureCalculator.calculate_sag(
                belt_width=belt_width,
                num_cylinders=num_cylinders,
                cylinder_diameter=cylinder_diameter,
                piston_diameter=piston_diameter,
                air_pressure_setting=float(
                    data["air_pressure_setting"]
                ),
                span_sag=float(data["span_sag"]),
                product_weight=float(data["product_weight"]),
            )

            return jsonify({
                "success": True,
                "action": action,
                "area_per_cylinder": round(
                    result["Area Per Cylinder"], 2
                ),
                "total_cylinder_area": round(
                    result["Total Cylinder Area"], 2
                ),
                "belt_weight_per_ft": round(
                    result["Belt Weight Per Linear Foot"], 2
                ),
                "deflection": round(
                    result["Deflection Between Supports"], 4
                ),
            })

        result = AirPressureCalculator.calculate_pressure_for_sag(
            belt_width=belt_width,
            num_cylinders=num_cylinders,
            cylinder_diameter=cylinder_diameter,
            piston_diameter=piston_diameter,
            product_weight=float(data["product_weight"]),
            deflection_required=float(
                data["deflection_required"]
            ),
            span_required=float(data["span_required"]),
        )

        return jsonify({
            "success": True,
            "action": action,
            "area_per_cylinder": round(
                result["Area Per Cylinder"], 2
            ),
            "total_cylinder_area": round(
                result["Total Cylinder Area"], 2
            ),
            "belt_weight_per_ft": round(
                result["Belt Weight Per Linear Foot"], 2
            ),
            "required_tension_drive": round(
                result["Required Tension At Drive"]
            ),
            "required_air_pressure": round(
                result["Required Air Pressure"], 1
            ),
        })

    except (ValueError, TypeError, KeyError) as ex:
        return jsonify({"error": f"Invalid input: {ex}"}), 400

    except Exception:
        app.logger.exception(
            "CB5 air-pressure calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


@app.route("/belt-types", methods=["GET"])
def belt_types():

    try:
        initialize_belt_database()

        connection = get_db_connection()

        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT DISTINCT belt_type
                FROM belt_allowable_tension
                ORDER BY belt_type;
            """)

            rows = cursor.fetchall()

        connection.close()

        return jsonify([row[0] for row in rows])

    except Exception as ex:

        return jsonify({
            "error": str(ex)
        }), 500

@app.route("/pitches", methods=["GET"])
def pitches():

    belt_type = request.args.get("belt_type", "").strip()

    if not belt_type:
        return jsonify({
            "error": "belt_type is required"
        }), 400

    try:
        initialize_belt_database()

        connection = get_db_connection()

        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT pitch
                FROM belt_allowable_tension
                WHERE belt_type = %s
                ORDER BY pitch;
            """, (belt_type,))

            rows = cursor.fetchall()

        connection.close()

        if not rows:
            return jsonify({
                "error": "No pitches found for this belt type"
            }), 404

        return jsonify([float(row[0]) for row in rows])

    except Exception as ex:

        return jsonify({
            "error": str(ex)
        }), 500


@app.route("/max-tension", methods=["GET"])
def max_tension():

    belt_type = request.args.get("belt_type", "").strip()
    pitch = request.args.get("pitch", "").strip()

    if not belt_type:
        return jsonify({
            "error": "belt_type is required"
        }), 400

    if not pitch:
        return jsonify({
            "error": "pitch is required"
        }), 400

    try:
        pitch_value = float(pitch)

        initialize_belt_database()

        connection = get_db_connection()

        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT allowable_tension
                FROM belt_allowable_tension
                WHERE belt_type = %s
                  AND pitch = %s;
            """, (belt_type, pitch_value))

            row = cursor.fetchone()

        connection.close()

        if row is None:
            return jsonify({
                "error": "No allowable tension found"
            }), 404

        return jsonify({
            "belt_type": belt_type,
            "pitch": pitch_value,
            "maximum_allowable_tension": row[0],
            "unit": "lbs"
        })

    except ValueError:

        return jsonify({
            "error": "pitch must be numeric"
        }), 400

    except Exception as ex:

        return jsonify({
            "error": str(ex)
        }), 500



# ==========================================================
# BELT WEIGHT & PACKING CALCULATOR
# The engineering tables and formulas below run only on Render.
# ==========================================================

LBFT_TO_KGM = 1.4881639436
LB_TO_KG = 0.45359237
IN_TO_MM = 25.4
FT_TO_M = 0.3048

PACKING = {
    "pipe_diameter_in": 1.43,
    "belt_thickness_in": 0.50,
    "plywood_weight_lb_ft2": 2.85,
    "standard_roll_length_ft": 50,
    "maximum_box_length_in": 99,
    "packing_clearance_in": 6,
}

MESH_075 = {
    "none": ("No mesh", 0, 0),
    "12-16-17": ("12-16-17", 0.34, 0.03),
    "12-16-16": ("12-16-16", 0.45, 0.032),
    "18-16-17": ("18-16-17", 0.48, 0.03),
    "18-16-16": ("18-16-16", 0.65, 0.032),
    "24-16-17": ("24-16-17", 0.63, 0.03),
    "24-16-16": ("24-16-16", 0.85, 0.032),
    "30-16-17": ("30-16-17", 0.78, 0.03),
    "30-16-16": ("30-16-16", 1.05, 0.032),
    "36-16-17": ("36-16-17", 0.93, 0.03),
    "36-16-16": ("36-16-16", 1.26, 0.032),
    "42-16-17": ("42-16-17", 1.08, 0.03),
    "42-16-16": ("42-16-16", 1.47, 0.032),
    "48-16-17": ("48-16-17", 1.24, 0.03),
    "48-16-16": ("48-16-16", 1.67, 0.032),
    "54-16-17": ("54-16-17", 1.39, 0.03),
    "54-16-16": ("54-16-16", 1.88, 0.032),
}

MESH_100 = {
    "none": ("No mesh", 0, 0),
    "12-12-17": ("B12-12-17", 0.31, 0.02),
    "12-12-16": ("B12-12-16", 0.39, 0.028),
    "18-12-17": ("B18-12-17", 0.46, 0.02),
    "18-12-16": ("B18-12-16", 0.57, 0.028),
    "24-12-17": ("B24-12-17", 0.60, 0.02),
    "24-12-16": ("B24-12-16", 0.76, 0.028),
    "30-12-17": ("B30-12-17", 0.75, 0.02),
    "30-12-16": ("B30-12-16", 0.94, 0.028),
    "36-12-17": ("B36-12-17", 0.90, 0.02),
    "36-12-16": ("B36-12-16", 1.12, 0.028),
    "42-12-17": ("B42-12-17", 1.05, 0.02),
    "42-12-16": ("B42-12-16", 1.31, 0.028),
    "48-12-17": ("B48-12-17", 1.20, 0.02),
    "48-12-16": ("B48-12-16", 1.49, 0.028),
    "54-12-17": ("B54-12-17", 1.34, 0.02),
    "54-12-16": ("B54-12-16", 1.68, 0.028),
}

MESH_120 = {
    "none": ("No mesh", 0, 0),
    "18-10-17": ("18-10-17", 0.42, 0.02),
    "18-10-16": ("18-10-16", 0.57, 0.02),
    "24-10-17": ("24-10-17", 0.56, 0.02),
    "24-10-16": ("24-10-16", 0.75, 0.02),
    "30-10-17": ("30-10-17", 0.69, 0.02),
    "30-10-16": ("30-10-16", 0.93, 0.02),
    "36-10-17": ("36-10-17", 0.83, 0.02),
    "36-10-16": ("36-10-16", 1.12, 0.02),
    "42-10-17": ("42-10-17", 0.97, 0.02),
    "42-10-16": ("42-10-16", 1.30, 0.02),
    "48-10-17": ("48-10-17", 1.10, 0.02),
    "48-10-16": ("48-10-16", 1.49, 0.02),
    "54-10-17": ("54-10-17", 1.24, 0.02),
    "54-10-16": ("54-10-16", 1.67, 0.02),
}

MESH_150 = {
    "none": ("No mesh", 0, 0),
    "18-8-16": ("18-8-16", 0.53, 0),
    "24-8-16": ("24-8-16", 0.69, 0),
    "30-8-16": ("30-8-16", 0.86, 0),
    "36-8-16": ("36-8-16", 1.03, 0),
    "36-8-17": ("36-8-17", 0.78, 0),
    "42-8-16": ("42-8-16", 1.20, 0),
    "42-8-17": ("42-8-17", 0.91, 0),
    "48-8-16": ("48-8-16", 1.37, 0),
    "48-8-17": ("48-8-17", 1.03, 0),
    "54-8-16": ("54-8-16", 1.54, 0),
    "54-8-17": ("54-8-17", 1.16, 0),
}

OG150_BASE_TABLE = [
    (12, 2.30), (14, 2.49), (16, 2.69), (18, 2.88), (20, 3.08),
    (22, 3.28), (24, 3.47), (26, 3.67), (28, 3.86), (30, 4.06),
    (32, 4.26), (34, 4.45), (36, 4.65), (38, 4.84), (40, 5.04),
    (42, 5.24), (44, 5.43), (46, 5.63), (48, 5.82), (50, 6.02),
    (52, 6.22), (54, 6.41), (56, 6.61), (58, 6.80), (60, 7.00),
]

BELT_WEIGHT_DEFINITIONS = {
    "ofe1": {"mesh": None, "thickness_in": 0.50, "minimum_width": 6},
    "ofe2": {"mesh": None, "thickness_in": 0.50, "minimum_width": 6},
    "og075": {"mesh": MESH_075, "thickness_in": 0.4375, "minimum_width": 6},
    "og100": {"mesh": MESH_100, "thickness_in": 0.50, "minimum_width": 6},
    "og120": {"mesh": MESH_120, "thickness_in": 0.625, "minimum_width": 6},
    "og150": {
        "mesh": MESH_150,
        "thickness_in": 0.625,
        "minimum_width": 12,
        "maximum_width": 60,
    },
    "srog075": {
        "mesh": MESH_075,
        "thickness_in": 0.4375,
        "minimum_width": 8,
        "center_link": True,
    },
}


def interpolate_table(table, width):
    if width < table[0][0] or width > table[-1][0]:
        raise ValueError(
            "The 1.5-inch Omni-Grid width must be between 12 and 60 inches."
        )

    for index, row in enumerate(table):
        if width == row[0]:
            return row[1]

        if width < row[0]:
            width1, weight1 = table[index - 1]
            width2, weight2 = row
            return weight1 + ((width - width1) / (width2 - width1)) * (
                weight2 - weight1
            )

    return table[-1][1]


def belt_weight_per_foot(belt_type, width_in, mesh_key, center_link_in):
    definition = BELT_WEIGHT_DEFINITIONS[belt_type]
    mesh_table = definition.get("mesh")
    mesh = mesh_table.get(mesh_key) if mesh_table else None

    if mesh_table and mesh is None:
        raise ValueError("Invalid mesh selection.")

    mesh_weight = mesh[1] if mesh else 0
    allowance = mesh[2] if mesh else 0

    if belt_type == "ofe1":
        return (((width_in - 0.97) / 12) * 3.10) + 0.04

    if belt_type == "ofe2":
        return (((width_in - 0.97) / 12) * 3.35) + 0.04

    if belt_type == "og075":
        base = (0.008396 * width_in * 16) + (0.021 * 32) + 0.04
        overlay = mesh_weight * max(0, width_in - 2.224) / 12
        return base + overlay + allowance

    if belt_type == "og100":
        base = (0.008396 * width_in * 11.1) + (0.0348 * 22.2)
        overlay = mesh_weight * max(0, width_in - 2.5) / 12
        return base + overlay + allowance + (0.04 if mesh_weight > 0 else 0)

    if belt_type == "og120":
        base = (0.009759 * width_in * 10) + (0.0785 * 20) + 0.054
        overlay = mesh_weight * max(0, width_in - 3) / 12
        return base + overlay + allowance

    if belt_type == "og150":
        base = interpolate_table(OG150_BASE_TABLE, width_in)
        conveying_surface_ft = max(0, width_in - 2.75) / 12
        return base + mesh_weight * conveying_surface_ft

    if belt_type == "srog075":
        usable_center = max(0, min(center_link_in, width_in - 1.668))
        base = (
            (0.008396 * width_in * 16)
            + (0.021 * 16)
            + (0.027 * 16)
            + (0.0348 * 16)
            + 0.04
        )
        center_mesh = mesh_weight * max(0, usable_center - 1.668) / 12
        outer_mesh = (
            mesh_weight
            * (16 / 12)
            * max(0, width_in - usable_center - 1.668)
            / 12
        )
        return (
            base
            + center_mesh
            + outer_mesh
            + (allowance + 0.04 if mesh_weight > 0 else 0)
        )

    raise ValueError("Unsupported belt type.")


def excel_ceiling(value, significance=1):
    if not math.isfinite(value):
        return 0
    return math.ceil(value / significance) * significance


def excel_floor(value, significance=1):
    if not math.isfinite(value):
        return 0
    return math.floor(value / significance) * significance


def build_diameter_table(belt_thickness_in):
    table = []
    diameter = PACKING["pipe_diameter_in"] + 2 * belt_thickness_in
    accumulated_length = 0

    for _ in range(34):
        accumulated_length += math.pi * (diameter - belt_thickness_in) / 12
        diameter += 1
        table.append(
            {"footage": accumulated_length, "diameter_in": diameter}
        )

    return table


def diameter_lookup(table, footage):
    if not math.isfinite(footage) or footage <= 0:
        return 0

    selected = table[0]["diameter_in"]

    for row in table:
        if row["footage"] <= footage:
            selected = row["diameter_in"]
        else:
            break

    return selected


def calculate_crate_weight(length_in, width_in, height_in):
    top_bottom = excel_ceiling(length_in * width_in * 2 / 144, 1)
    short_sides = excel_ceiling(width_in * height_in * 2 / 144, 1)
    long_sides = excel_ceiling(length_in * height_in * 2 / 144, 1)
    total_square_feet = top_bottom + short_sides + long_sides

    return {
        "total_square_feet": total_square_feet,
        "tare_lb": total_square_feet * PACKING["plywood_weight_lb_ft2"],
    }


def calculate_packing(width_in, length_ft, belt_thickness_in):
    diameter_table = build_diameter_table(belt_thickness_in)

    standard_roll_diameter = diameter_lookup(
        diameter_table,
        PACKING["standard_roll_length_ft"],
    )

    if length_ft <= 100:
        rolls_across = 1
    elif length_ft <= 200:
        rolls_across = 2
    else:
        rolls_across = 2 if width_in * 3 > 89 else 3

    rolls_allowed_by_box_length = excel_floor(
        PACKING["maximum_box_length_in"] / width_in,
        1,
    )

    rolls_across = min(
        rolls_across,
        max(1, rolls_allowed_by_box_length),
    )

    footage_per_main_box = rolls_across * 100

    simple_main_box_count = excel_floor(
        length_ft / footage_per_main_box,
        1,
    )

    unrounded_remainder = (
        length_ft
        - simple_main_box_count * footage_per_main_box
    )

    remainder_ratio = (
        abs(unrounded_remainder) / footage_per_main_box
    )

    calculated_main_box_count = simple_main_box_count + (
        1 if remainder_ratio >= 0.5 else 0
    )

    excess_check = (
        calculated_main_box_count * footage_per_main_box
        > length_ft
    )

    if excess_check:
        main_boxes_before_adjustment = calculated_main_box_count
    else:
        main_boxes_before_adjustment = (
            calculated_main_box_count - 1
            if calculated_main_box_count * footage_per_main_box
            - length_ft
            > 0
            else calculated_main_box_count
        )

    actual_leftover = (
        0
        if excess_check
        else length_ft
        - main_boxes_before_adjustment * footage_per_main_box
    )

    leftover_roll_count = (
        actual_leftover
        / PACKING["standard_roll_length_ft"]
    )

    rounded_leftover_roll_count = (
        excel_ceiling(leftover_roll_count, 1)
        if leftover_roll_count > 1
        else 0
    )

    main_box_quantity = main_boxes_before_adjustment

    if (
        rounded_leftover_roll_count > 2
        and rounded_leftover_roll_count < 5
        and rolls_across == 2
    ):
        main_box_quantity += 1
        actual_leftover = 0

    elif (
        rounded_leftover_roll_count > 4
        and rolls_across == 3
    ):
        main_box_quantity += 1
        actual_leftover = 0

    box_types = []

    if main_box_quantity > 0:
        main_length_in = (
            rolls_across * width_in
            + PACKING["packing_clearance_in"]
        )

        main_width_in = (
            excel_ceiling(
                standard_roll_diameter
                + PACKING["packing_clearance_in"],
                1,
            )
            if length_ft == 50
            else excel_ceiling(
                2 * standard_roll_diameter
                + PACKING["packing_clearance_in"],
                1,
            )
        )

        main_height_in = excel_ceiling(
            standard_roll_diameter
            + PACKING["packing_clearance_in"],
            1,
        )

        crate = calculate_crate_weight(
            main_length_in,
            main_width_in,
            main_height_in,
        )

        main_footage_total = length_ft - actual_leftover

        main_footage_per_box = (
            main_footage_total / main_box_quantity
        )

        box_types.append(
            {
                "quantity": main_box_quantity,
                "length_in": main_length_in,
                "width_in": main_width_in,
                "height_in": main_height_in,
                "tare_each_lb": crate["tare_lb"],
                "footage_per_box_ft": main_footage_per_box,
            }
        )

    remaining_rolls = (
        actual_leftover
        / PACKING["standard_roll_length_ft"]
    )

    if remaining_rolls > 0 and remaining_rolls < 3:
        if remaining_rolls <= 1:
            roll_count = excel_ceiling(
                remaining_rolls,
                1,
            )

            roll_length_ft = actual_leftover / roll_count

            roll_diameter_in = diameter_lookup(
                diameter_table,
                roll_length_ft,
            )

            second_length_in = (
                roll_count * width_in
                + PACKING["packing_clearance_in"]
            )

            second_width_in = excel_ceiling(
                roll_diameter_in
                + PACKING["packing_clearance_in"],
                1,
            )

            second_height_in = second_width_in

        else:
            calculated_rolls_across = (
                1
                if actual_leftover <= 100
                else 2
                if actual_leftover <= 200
                else 3
            )

            maximum_rolls_across = excel_floor(
                PACKING["maximum_box_length_in"]
                / width_in,
                1,
            )

            actual_rolls_across = min(
                calculated_rolls_across,
                max(1, maximum_rolls_across),
            )

            second_length_in = (
                actual_rolls_across * width_in
                + PACKING["packing_clearance_in"]
            )

            second_width_in = (
                excel_ceiling(
                    standard_roll_diameter
                    + PACKING["packing_clearance_in"],
                    1,
                )
                if actual_leftover <= 50
                else excel_ceiling(
                    2 * standard_roll_diameter
                    + PACKING["packing_clearance_in"],
                    1,
                )
            )

            second_height_in = excel_ceiling(
                standard_roll_diameter
                + PACKING["packing_clearance_in"],
                1,
            )

        crate = calculate_crate_weight(
            second_length_in,
            second_width_in,
            second_height_in,
        )

        box_types.append(
            {
                "quantity": 1,
                "length_in": second_length_in,
                "width_in": second_width_in,
                "height_in": second_height_in,
                "tare_each_lb": crate["tare_lb"],
                "footage_per_box_ft": actual_leftover,
            }
        )

    packed_footage = sum(
        box["quantity"] * box["footage_per_box_ft"]
        for box in box_types
    )

    if abs(packed_footage - length_ft) > 0.01:
        raise ValueError(
            f"Packing footage mismatch: boxes contain "
            f"{packed_footage:.2f} ft, but the belt length is "
            f"{length_ft:.2f} ft."
        )

    total_quantity = sum(
        box["quantity"]
        for box in box_types
    )

    total_tare_lb = sum(
        box["quantity"] * box["tare_each_lb"]
        for box in box_types
    )

    return {
        "quantity": total_quantity,
        "total_tare_lb": total_tare_lb,
        "box_types": box_types,
    }
    

@app.route("/belt-weight-options", methods=["GET"])
def belt_weight_options():
    belt_type = request.args.get("belt_type", "").strip()

    if belt_type not in BELT_WEIGHT_DEFINITIONS:
        return jsonify({"error": "Invalid belt type."}), 400

    definition = BELT_WEIGHT_DEFINITIONS[belt_type]
    mesh_table = definition.get("mesh")

    return jsonify(
        {
            "meshes": (
                [
                    {"value": key, "label": values[0]}
                    for key, values in mesh_table.items()
                ]
                if mesh_table
                else []
            ),
            "center_link": bool(definition.get("center_link")),
        }
    )


@app.route("/belt-weight-packing", methods=["POST"])
def belt_weight_packing():
    data = request.get_json(silent=True) or {}

    try:
        belt_type = str(data.get("belt_type", "")).strip()
        width = float(data.get("width", 0))
        length = float(data.get("length", 0))
        width_unit = str(data.get("width_unit", "in")).strip()
        length_unit = str(data.get("length_unit", "ft")).strip()
        mesh_key = str(data.get("mesh", "none")).strip() or "none"

        center_link = float(
            data.get("center_link", 0) or 0
        )

        center_link_unit = str(
            data.get("center_link_unit", "in")
        ).strip()

        if belt_type not in BELT_WEIGHT_DEFINITIONS:
            raise ValueError(
                "Please select a valid belt type."
            )

        if not math.isfinite(width) or width <= 0:
            raise ValueError(
                "Please enter a valid belt width."
            )

        if not math.isfinite(length) or length <= 0:
            raise ValueError(
                "Please enter a valid belt length."
            )

        if width_unit not in {"in", "mm"}:
            raise ValueError("Invalid width unit.")

        if length_unit not in {"ft", "m"}:
            raise ValueError("Invalid length unit.")

        if center_link_unit not in {"in", "mm"}:
            raise ValueError("Invalid center-link unit.")

        width_in = (
            width / IN_TO_MM
            if width_unit == "mm"
            else width
        )

        length_ft = (
            length / FT_TO_M
            if length_unit == "m"
            else length
        )

        center_link_in = (
            center_link / IN_TO_MM
            if center_link_unit == "mm"
            else center_link
        )

        definition = BELT_WEIGHT_DEFINITIONS[belt_type]

        if width_in < definition["minimum_width"]:
            raise ValueError(
                f"The selected belt requires a width of at least "
                f"{definition['minimum_width']} inches."
            )

        maximum_width = definition.get("maximum_width")

        if maximum_width and width_in > maximum_width:
            raise ValueError(
                f"The selected belt supports widths up to "
                f"{maximum_width} inches in this calculator."
            )

        if (
            definition.get("center_link")
            and center_link_in >= width_in
        ):
            raise ValueError(
                "Center-link coverage must be smaller than "
                "the overall belt width."
            )

        weight_lb_ft = belt_weight_per_foot(
            belt_type,
            width_in,
            mesh_key,
            center_link_in,
        )

        if (
            not math.isfinite(weight_lb_ft)
            or weight_lb_ft <= 0
        ):
            raise ValueError(
                "The selected values did not produce "
                "a valid belt weight."
            )

        weight_kg_m = weight_lb_ft * LBFT_TO_KGM

        raw_total_net_lb = weight_lb_ft * length_ft

        # Total displayed belt weight is rounded upward
        # according to the existing workbook behavior.
        workbook_net_belt_lb = excel_ceiling(
            raw_total_net_lb,
            1,
        )

        packing = calculate_packing(
            width_in,
            length_ft,
            definition["thickness_in"],
        )

        allocated_net_lb = 0.0
        box_types = packing["box_types"]

        for index, box in enumerate(box_types):
            quantity = box["quantity"]

            if quantity <= 0:
                raise ValueError(
                    "Invalid packing box quantity."
                )

            # The normal belt weight allocated to this box type.
            calculated_net_each_lb = (
                weight_lb_ft
                * box["footage_per_box_ft"]
            )

            # The final box type absorbs the small difference
            # caused by rounding the total belt weight upward.
            if index == len(box_types) - 1:
                remaining_net_lb = (
                    workbook_net_belt_lb
                    - allocated_net_lb
                )

                net_each_lb = (
                    remaining_net_lb / quantity
                )
            else:
                net_each_lb = calculated_net_each_lb

            type_net_total_lb = (
                net_each_lb * quantity
            )

            allocated_net_lb += type_net_total_lb

            tare_each_lb = box["tare_each_lb"]

            gross_each_lb = (
                net_each_lb + tare_each_lb
            )

            box["net_belt_weight_each_lb"] = (
                net_each_lb
            )

            box["net_belt_weight_each_kg"] = (
                net_each_lb * LB_TO_KG
            )

            box["gross_weight_each_lb"] = (
                gross_each_lb
            )

            box["gross_weight_each_kg"] = (
                gross_each_lb * LB_TO_KG
            )

            box["net_belt_weight_total_lb"] = (
                type_net_total_lb
            )

            box["tare_weight_total_lb"] = (
                tare_each_lb * quantity
            )

            box["gross_weight_total_lb"] = (
                gross_each_lb * quantity
            )

        # Verify that all box belt weights equal the total belt weight.
        calculated_box_net_lb = sum(
            box["quantity"]
            * box["net_belt_weight_each_lb"]
            for box in box_types
        )

        if (
            abs(
                calculated_box_net_lb
                - workbook_net_belt_lb
            )
            > 0.01
        ):
            raise ValueError(
                "The sum of the belt weights assigned "
                "to the boxes does not match the total "
                "net belt weight."
            )

        total_tare_lb = packing["total_tare_lb"]

        gross_lb = (
            workbook_net_belt_lb
            + total_tare_lb
        )

        calculated_box_gross_lb = sum(
            box["quantity"]
            * box["gross_weight_each_lb"]
            for box in box_types
        )

        if abs(calculated_box_gross_lb - gross_lb) > 0.01:
            raise ValueError(
                "The sum of the gross box weights "
                "does not match the gross shipping weight."
            )

        return jsonify(
            {
                "success": True,
                "weight_lb_ft": round(
                    weight_lb_ft,
                    8,
                ),
                "weight_kg_m": round(
                    weight_kg_m,
                    8,
                ),
                "net_weight_lb": round(
                    workbook_net_belt_lb,
                    8,
                ),
                "net_weight_kg": round(
                    workbook_net_belt_lb * LB_TO_KG,
                    8,
                ),
                "box_quantity": packing["quantity"],
                "box_weight_lb": round(
                    total_tare_lb,
                    8,
                ),
                "box_weight_kg": round(
                    total_tare_lb * LB_TO_KG,
                    8,
                ),
                "gross_weight_lb": round(
                    gross_lb,
                    8,
                ),
                "gross_weight_kg": round(
                    gross_lb * LB_TO_KG,
                    8,
                ),
                "box_types": box_types,
            }
        )

    except (TypeError, ValueError) as ex:
        return jsonify({
            "error": str(ex)
        }), 400

    except Exception:
        app.logger.exception(
            "Belt weight and packing calculation failed."
        )

        return jsonify({
            "error": (
                "The server could not complete "
                "the calculation."
            )
        }), 500



# ==========================================================
# STACKER OUTFEED DRIVE RATIO CALCULATOR
# The sprocket search and ranking logic runs only on Render.
# ==========================================================

class StackerDriveRatioCalculator:
    @staticmethod
    def calculate(drive_rpm, belt_rpm, minimum_teeth, maximum_teeth):
        if not math.isfinite(drive_rpm) or drive_rpm <= 0:
            raise ValueError("Outfeed drive shaft RPM must be greater than zero.")
        if not math.isfinite(belt_rpm) or belt_rpm <= 0:
            raise ValueError("Belt outfeed shaft RPM must be greater than zero.")
        if int(minimum_teeth) != minimum_teeth or int(maximum_teeth) != maximum_teeth:
            raise ValueError("Minimum and maximum sprocket tooth counts must be whole numbers.")

        minimum_teeth = int(minimum_teeth)
        maximum_teeth = int(maximum_teeth)

        if minimum_teeth < 5 or maximum_teeth < 5:
            raise ValueError("Sprocket tooth counts must be at least 5.")
        if minimum_teeth > maximum_teeth:
            raise ValueError("Minimum sprocket teeth cannot be greater than maximum sprocket teeth.")
        if maximum_teeth > 200:
            raise ValueError("Maximum sprocket teeth cannot exceed 200.")

        required_ratio = belt_rpm / drive_rpm
        combinations = []

        for drive_teeth in range(minimum_teeth, maximum_teeth + 1):
            for driven_teeth in range(minimum_teeth, maximum_teeth + 1):
                ratio = drive_teeth / driven_teeth
                predicted_rpm = drive_rpm * ratio
                rpm_difference = predicted_rpm - belt_rpm
                speed_error_percent = (rpm_difference / belt_rpm) * 100

                combinations.append({
                    "drive_teeth": drive_teeth,
                    "driven_teeth": driven_teeth,
                    "ratio": ratio,
                    "predicted_rpm": predicted_rpm,
                    "rpm_difference": rpm_difference,
                    "speed_error_percent": speed_error_percent,
                    "absolute_error": abs(speed_error_percent),
                })

        combinations.sort(key=lambda item: (
            item["absolute_error"],
            item["drive_teeth"] + item["driven_teeth"],
            item["drive_teeth"],
        ))

        return {
            "required_ratio": required_ratio,
            "combinations": combinations[:10],
        }


@app.route("/stacker-drive-ratio", methods=["POST"])
def stacker_drive_ratio():
    data = request.get_json(silent=True) or {}
    required = ["drive_rpm", "belt_rpm", "minimum_teeth", "maximum_teeth"]
    missing = [field for field in required if field not in data or data[field] in (None, "")]

    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    try:
        result = StackerDriveRatioCalculator.calculate(
            float(data["drive_rpm"]),
            float(data["belt_rpm"]),
            float(data["minimum_teeth"]),
            float(data["maximum_teeth"]),
        )

        return jsonify({
            "success": True,
            "required_ratio": round(result["required_ratio"], 10),
            "combinations": [{
                "drive_teeth": item["drive_teeth"],
                "driven_teeth": item["driven_teeth"],
                "ratio": round(item["ratio"], 10),
                "predicted_rpm": round(item["predicted_rpm"], 10),
                "rpm_difference": round(item["rpm_difference"], 10),
                "speed_error_percent": round(item["speed_error_percent"], 10),
            } for item in result["combinations"]],
        })

    except (TypeError, ValueError) as ex:
        return jsonify({"error": str(ex)}), 400
    except Exception:
        app.logger.exception("Stacker drive ratio calculation failed.")
        return jsonify({"error": "The server could not complete the calculation."}), 500


# ==========================================================
# BELT SPROCKET CONVERSION CALCULATOR
# All conversion and drive-correction formulas run on Render.
# ==========================================================

class BeltSprocketConversionCalculator:
    @staticmethod
    def to_inches(value, unit):
        if unit == "in":
            return value
        if unit == "mm":
            return value / 25.4
        raise ValueError("Pitch unit must be 'in' or 'mm'.")

    @staticmethod
    def from_inches(value, unit):
        if unit == "in":
            return value
        if unit == "mm":
            return value * 25.4
        raise ValueError("Display unit must be 'in' or 'mm'.")

    @staticmethod
    def calculate(existing_pitch, existing_pitch_unit, existing_teeth,
                  new_pitch, new_pitch_unit, existing_speed,
                  speed_unit, tolerance, compare_range):

        if existing_pitch <= 0 or new_pitch <= 0:
            raise ValueError("Belt pitches must be greater than zero.")

        if existing_teeth <= 0 or int(existing_teeth) != existing_teeth:
            raise ValueError(
                "Existing sprocket teeth must be a positive whole number."
            )

        if existing_speed is not None and (
            not math.isfinite(existing_speed) or existing_speed < 0
        ):
            raise ValueError(
                "Existing belt speed must be zero or greater."
            )

        if speed_unit not in {"ft/min", "m/min"}:
            raise ValueError("Invalid belt speed unit.")

        tolerance = max(0.0, tolerance)
        compare_range = min(5, max(1, int(round(compare_range))))
        existing_teeth = int(existing_teeth)

        existing_pitch_inches = (
            BeltSprocketConversionCalculator.to_inches(
                existing_pitch, existing_pitch_unit
            )
        )
        new_pitch_inches = (
            BeltSprocketConversionCalculator.to_inches(
                new_pitch, new_pitch_unit
            )
        )

        original_travel_inches = (
            existing_pitch_inches * existing_teeth
        )
        ideal_teeth = original_travel_inches / new_pitch_inches
        recommended_teeth = max(1, round(ideal_teeth))
        new_travel_inches = new_pitch_inches * recommended_teeth
        relative_speed = new_travel_inches / original_travel_inches
        speed_error_percent = (relative_speed - 1) * 100

        display_unit = (
            existing_pitch_unit
            if existing_pitch_unit == new_pitch_unit
            else "in"
        )

        original_travel_display = (
            BeltSprocketConversionCalculator.from_inches(
                original_travel_inches, display_unit
            )
        )
        new_travel_display = (
            BeltSprocketConversionCalculator.from_inches(
                new_travel_inches, display_unit
            )
        )

        resulting_speed = None
        if existing_speed is not None and existing_speed > 0:
            resulting_speed = existing_speed * relative_speed

        minimum_teeth = max(
            1, math.floor(ideal_teeth) - compare_range
        )
        maximum_teeth = (
            math.ceil(ideal_teeth) + compare_range
        )

        comparisons = []

        for teeth in range(minimum_teeth, maximum_teeth + 1):
            travel_inches = new_pitch_inches * teeth
            ratio = travel_inches / original_travel_inches
            error_percent = (ratio - 1) * 100
            travel_display = (
                BeltSprocketConversionCalculator.from_inches(
                    travel_inches, display_unit
                )
            )

            if teeth == recommended_teeth:
                evaluation = "Recommended"
            elif abs(error_percent) <= tolerance:
                evaluation = "Within tolerance"
            else:
                evaluation = "Outside tolerance"

            comparisons.append({
                "teeth": teeth,
                "travel_per_revolution": travel_display,
                "relative_speed_percent": ratio * 100,
                "speed_error_percent": error_percent,
                "evaluation": evaluation,
                "recommended": teeth == recommended_teeth,
            })

        return {
            "original_travel": original_travel_display,
            "ideal_teeth": ideal_teeth,
            "recommended_teeth": recommended_teeth,
            "new_travel": new_travel_display,
            "relative_speed_percent": relative_speed * 100,
            "resulting_speed": resulting_speed,
            "speed_error_percent": speed_error_percent,
            "within_tolerance": abs(speed_error_percent) <= tolerance,
            "display_unit": display_unit,
            "speed_unit": speed_unit,
            "comparisons": comparisons,
        }

    @staticmethod
    def correction(existing_pitch, existing_pitch_unit, existing_teeth,
                   new_pitch, new_pitch_unit, selected_teeth,
                   method, method_inputs):

        if existing_pitch <= 0 or new_pitch <= 0:
            raise ValueError("Belt pitches must be greater than zero.")

        if existing_teeth <= 0 or int(existing_teeth) != existing_teeth:
            raise ValueError(
                "Existing sprocket teeth must be a positive whole number."
            )

        if selected_teeth <= 0 or int(selected_teeth) != selected_teeth:
            raise ValueError(
                "Selected belt sprocket teeth must be a positive whole number."
            )

        existing_pitch_inches = (
            BeltSprocketConversionCalculator.to_inches(
                existing_pitch, existing_pitch_unit
            )
        )
        new_pitch_inches = (
            BeltSprocketConversionCalculator.to_inches(
                new_pitch, new_pitch_unit
            )
        )

        original_travel_inches = (
            existing_pitch_inches * int(existing_teeth)
        )
        selected_travel_inches = (
            new_pitch_inches * int(selected_teeth)
        )

        correction_factor = (
            original_travel_inches / selected_travel_inches
        )
        selected_relative_speed = (
            selected_travel_inches / original_travel_inches
        )
        selected_error_percent = (
            selected_relative_speed - 1
        ) * 100

        result = {
            "method": method,
            "correction_factor": correction_factor,
            "selected_error_percent": selected_error_percent,
        }

        if method == "chain":
            driver_teeth = float(
                method_inputs.get("driver_teeth", 0)
            )
            driven_teeth = float(
                method_inputs.get("driven_teeth", 0)
            )

            if (
                driver_teeth <= 0 or driven_teeth <= 0
                or int(driver_teeth) != driver_teeth
                or int(driven_teeth) != driven_teeth
            ):
                raise ValueError(
                    "Chain sprocket teeth must be positive whole numbers."
                )

            driver_teeth = int(driver_teeth)
            driven_teeth = int(driven_teeth)

            current_ratio = driver_teeth / driven_teeth
            required_ratio = current_ratio * correction_factor

            theoretical_driver = required_ratio * driven_teeth
            recommended_driver = max(1, round(theoretical_driver))
            achieved_ratio_option_1 = (
                recommended_driver / driven_teeth
            )
            final_ratio_option_1 = (
                selected_relative_speed
                * (achieved_ratio_option_1 / current_ratio)
            )
            final_error_option_1 = (
                final_ratio_option_1 - 1
            ) * 100

            theoretical_driven = driver_teeth / required_ratio
            recommended_driven = max(1, round(theoretical_driven))
            achieved_ratio_option_2 = (
                driver_teeth / recommended_driven
            )
            final_ratio_option_2 = (
                selected_relative_speed
                * (achieved_ratio_option_2 / current_ratio)
            )
            final_error_option_2 = (
                final_ratio_option_2 - 1
            ) * 100

            result.update({
                "current_ratio": current_ratio,
                "required_ratio": required_ratio,
                "driver_teeth": driver_teeth,
                "driven_teeth": driven_teeth,
                "theoretical_driver": theoretical_driver,
                "recommended_driver": recommended_driver,
                "final_error_option_1": final_error_option_1,
                "theoretical_driven": theoretical_driven,
                "recommended_driven": recommended_driven,
                "final_error_option_2": final_error_option_2,
            })

        elif method == "pulley":
            driver_diameter = float(
                method_inputs.get("driver_diameter", 0)
            )
            driven_diameter = float(
                method_inputs.get("driven_diameter", 0)
            )

            if driver_diameter <= 0 or driven_diameter <= 0:
                raise ValueError(
                    "Pulley diameters must be positive values."
                )

            current_ratio = driver_diameter / driven_diameter
            required_ratio = current_ratio * correction_factor

            result.update({
                "current_ratio": current_ratio,
                "required_ratio": required_ratio,
                "required_driver": required_ratio * driven_diameter,
                "required_driven": driver_diameter / required_ratio,
            })

        elif method == "gearbox":
            gearbox_ratio = float(
                method_inputs.get("gearbox_ratio", 0)
            )

            if gearbox_ratio <= 0:
                raise ValueError(
                    "Gearbox reduction ratio must be positive."
                )

            result["required_gearbox_ratio"] = (
                gearbox_ratio / correction_factor
            )

        elif method == "vfd":
            current_frequency = float(
                method_inputs.get("current_frequency", 0)
            )

            if current_frequency <= 0:
                raise ValueError(
                    "VFD frequency must be positive."
                )

            result["required_frequency"] = (
                current_frequency * correction_factor
            )

        else:
            raise ValueError("Invalid correction method.")

        return result


@app.route("/belt-sprocket-conversion", methods=["POST"])
def belt_sprocket_conversion():
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "calculate")).strip().lower()

    try:
        existing_speed_raw = data.get("existing_speed")
        existing_speed = (
            None
            if existing_speed_raw in (None, "")
            else float(existing_speed_raw)
        )

        common = {
            "existing_pitch": float(data.get("existing_pitch", 0)),
            "existing_pitch_unit": str(
                data.get("existing_pitch_unit", "")
            ).strip(),
            "existing_teeth": float(data.get("existing_teeth", 0)),
            "new_pitch": float(data.get("new_pitch", 0)),
            "new_pitch_unit": str(
                data.get("new_pitch_unit", "")
            ).strip(),
        }

        if action == "calculate":
            result = BeltSprocketConversionCalculator.calculate(
                **common,
                existing_speed=existing_speed,
                speed_unit=str(
                    data.get("speed_unit", "ft/min")
                ).strip(),
                tolerance=float(data.get("tolerance", 0)),
                compare_range=float(data.get("compare_range", 2)),
            )

        elif action == "correction":
            result = BeltSprocketConversionCalculator.correction(
                **common,
                selected_teeth=float(
                    data.get("selected_teeth", 0)
                ),
                method=str(
                    data.get("method", "")
                ).strip().lower(),
                method_inputs=data.get("method_inputs") or {},
            )

        else:
            raise ValueError("Invalid calculation action.")

        return jsonify({
            "success": True,
            "action": action,
            "result": result,
        })

    except (TypeError, ValueError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Belt sprocket conversion calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


# ==========================================================
# OVEN BAND CYLINDER FORCE CALCULATOR
# All force, unit-conversion, utilization, and margin logic
# runs only on Render.
# ==========================================================

class OvenBandForceCalculator:
    LBF_TO_N = 4.4482216153
    IN_TO_MM = 25.4
    BAR_TO_PA = 100000.0
    PSI_TO_PA = 6894.757293168

    @staticmethod
    def calculate(
        unit_system,
        num_cylinders,
        bore_diameter,
        rod_diameter,
        pressure,
        pressure_unit,
        stroke_direction,
        efficiency_percent,
        mechanical_ratio,
        band_strength,
    ):
        if unit_system not in {"imperial", "metric"}:
            raise ValueError("Invalid unit system.")

        if (
            num_cylinders < 1
            or int(num_cylinders) != num_cylinders
        ):
            raise ValueError(
                "Enter a whole number of cylinders greater than zero."
            )

        if not math.isfinite(bore_diameter) or bore_diameter <= 0:
            raise ValueError(
                "Cylinder bore diameter must be greater than zero."
            )

        if not math.isfinite(rod_diameter) or rod_diameter < 0:
            raise ValueError("Rod diameter cannot be negative.")

        if stroke_direction not in {"extension", "retraction"}:
            raise ValueError("Invalid force direction.")

        if (
            stroke_direction == "retraction"
            and rod_diameter >= bore_diameter
        ):
            raise ValueError(
                "Rod diameter must be smaller than the cylinder bore diameter."
            )

        if not math.isfinite(pressure) or pressure < 0:
            raise ValueError("Pressure cannot be negative.")

        if pressure_unit not in {"bar", "psi"}:
            raise ValueError("Invalid pressure unit.")

        if (
            not math.isfinite(efficiency_percent)
            or efficiency_percent <= 0
            or efficiency_percent > 100
        ):
            raise ValueError(
                "Efficiency must be between 1% and 100%."
            )

        if (
            not math.isfinite(mechanical_ratio)
            or mechanical_ratio <= 0
        ):
            raise ValueError(
                "Mechanical ratio must be greater than zero."
            )

        if band_strength is not None and (
            not math.isfinite(band_strength)
            or band_strength <= 0
        ):
            raise ValueError(
                "Band strength must be greater than zero."
            )

        bore_mm = (
            bore_diameter
            if unit_system == "metric"
            else bore_diameter * OvenBandForceCalculator.IN_TO_MM
        )
        rod_mm = (
            rod_diameter
            if unit_system == "metric"
            else rod_diameter * OvenBandForceCalculator.IN_TO_MM
        )

        pressure_pa = (
            pressure * OvenBandForceCalculator.BAR_TO_PA
            if pressure_unit == "bar"
            else pressure * OvenBandForceCalculator.PSI_TO_PA
        )

        piston_area_mm2 = math.pi * bore_mm ** 2 / 4
        rod_area_mm2 = math.pi * rod_mm ** 2 / 4

        effective_area_mm2 = (
            piston_area_mm2
            if stroke_direction == "extension"
            else piston_area_mm2 - rod_area_mm2
        )

        theoretical_force_n = (
            pressure_pa * effective_area_mm2 / 1_000_000
        )

        efficiency = efficiency_percent / 100
        adjusted_force_n = theoretical_force_n * efficiency

        total_force_n = (
            adjusted_force_n
            * int(num_cylinders)
            * mechanical_ratio
        )

        band_tension_n = total_force_n / 2

        comparison = None

        if band_strength is not None:
            band_strength_n = (
                band_strength
                if unit_system == "metric"
                else band_strength * OvenBandForceCalculator.LBF_TO_N
            )

            utilization_percent = (
                band_tension_n / band_strength_n
            ) * 100

            margin_n = band_strength_n - band_tension_n

            if utilization_percent <= 80:
                status = "safe"
                message = (
                    "Calculated band tension is within the entered "
                    "band strength."
                )
            elif utilization_percent <= 100:
                status = "warning"
                message = (
                    "Caution: calculated band tension is close to "
                    "the entered band strength."
                )
            else:
                status = "danger"
                message = (
                    "Warning: calculated band tension exceeds the "
                    "entered band strength."
                )

            comparison = {
                "status": status,
                "message": message,
                "utilization_percent": utilization_percent,
                "margin_n": margin_n,
                "margin_lbf": (
                    margin_n / OvenBandForceCalculator.LBF_TO_N
                ),
            }

        return {
            "piston_area_mm2": piston_area_mm2,
            "effective_area_mm2": effective_area_mm2,
            "theoretical_force_n": theoretical_force_n,
            "adjusted_force_n": adjusted_force_n,
            "total_force_n": total_force_n,
            "band_tension_n": band_tension_n,
            "comparison": comparison,
        }


@app.route("/oven-band-force", methods=["POST"])
def oven_band_force():
    data = request.get_json(silent=True) or {}

    required_fields = [
        "unit_system",
        "num_cylinders",
        "bore_diameter",
        "rod_diameter",
        "pressure",
        "pressure_unit",
        "stroke_direction",
        "efficiency_percent",
        "mechanical_ratio",
    ]

    missing = [
        field for field in required_fields
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        band_strength_raw = data.get("band_strength")

        band_strength = (
            None
            if band_strength_raw in (None, "")
            else float(band_strength_raw)
        )

        result = OvenBandForceCalculator.calculate(
            unit_system=str(data["unit_system"]).strip(),
            num_cylinders=float(data["num_cylinders"]),
            bore_diameter=float(data["bore_diameter"]),
            rod_diameter=float(data["rod_diameter"]),
            pressure=float(data["pressure"]),
            pressure_unit=str(data["pressure_unit"]).strip(),
            stroke_direction=str(
                data["stroke_direction"]
            ).strip(),
            efficiency_percent=float(
                data["efficiency_percent"]
            ),
            mechanical_ratio=float(data["mechanical_ratio"]),
            band_strength=band_strength,
        )

        return jsonify({
            "success": True,
            "piston_area_mm2": round(
                result["piston_area_mm2"], 10
            ),
            "effective_area_mm2": round(
                result["effective_area_mm2"], 10
            ),
            "theoretical_force_n": round(
                result["theoretical_force_n"], 10
            ),
            "adjusted_force_n": round(
                result["adjusted_force_n"], 10
            ),
            "total_force_n": round(
                result["total_force_n"], 10
            ),
            "band_tension_n": round(
                result["band_tension_n"], 10
            ),
            "comparison": result["comparison"],
        })

    except (TypeError, ValueError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Oven band force calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500



# ==========================================================
# BELT TURN RATIO CALCULATOR
# The engineering formula runs only on Render.
# The website sends only the two pitch inputs and receives
# the calculated turn ratio.
# ==========================================================

class BeltTurnRatioCalculator:
    @staticmethod
    def calculate(extended_pitch, compressed_pitch):
        if not math.isfinite(extended_pitch) or extended_pitch <= 0:
            raise ValueError("Extended pitch must be greater than zero.")

        if not math.isfinite(compressed_pitch) or compressed_pitch <= 0:
            raise ValueError("Compressed pitch must be greater than zero.")

        if compressed_pitch >= extended_pitch:
            raise ValueError(
                "Compressed pitch must be smaller than extended pitch."
            )

        turn_ratio = compressed_pitch / (
            extended_pitch - compressed_pitch
        )

        if not math.isfinite(turn_ratio) or turn_ratio <= 0:
            raise ValueError(
                "The entered pitches did not produce a valid turn ratio."
            )

        return turn_ratio


@app.route("/turn-ratio", methods=["POST"])
def turn_ratio():
    data = request.get_json(silent=True) or {}

    required_fields = ["extended_pitch", "compressed_pitch"]

    missing = [
        field
        for field in required_fields
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        result = BeltTurnRatioCalculator.calculate(
            extended_pitch=float(data["extended_pitch"]),
            compressed_pitch=float(data["compressed_pitch"]),
        )

        return jsonify({
            "success": True,
            "turn_ratio": round(result, 4),
        })

    except (TypeError, ValueError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Belt turn ratio calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


# ==========================================================
# SIDE DRIVE SPIRAL DRIVE SIZING CALCULATOR
# All spiral, return-path, torque, power, drive-count and
# shaft-sizing calculations run only on Render.
# ==========================================================

class SideDriveSpiralSizingCalculator:
    @staticmethod
    def calculate(
        direction,
        production_rate,
        belt_width,
        belt_weight,
        turn_ratio,
        rail_friction,
        infeed_length,
        outfeed_length,
        tiers,
        tier_spacing,
        dwell_time,
        sprocket_radius,
        acceleration_time,
        allowable_tension,
        take_up_tension,
        return_length,
        return_friction,
        additional_return_resistance,
        drive_efficiency,
        service_factor,
        curve_drag_coefficient,
        allowable_shaft_shear_stress,
    ):
        numeric_values = {
            "Production rate": production_rate,
            "Belt width": belt_width,
            "Belt weight": belt_weight,
            "Turn ratio": turn_ratio,
            "Rail friction": rail_friction,
            "Infeed length": infeed_length,
            "Outfeed length": outfeed_length,
            "Number of tiers": tiers,
            "Tier spacing": tier_spacing,
            "Dwell time": dwell_time,
            "Sprocket radius": sprocket_radius,
            "Acceleration time": acceleration_time,
            "Allowable belt tension": allowable_tension,
            "Take-up tension": take_up_tension,
            "Return length": return_length,
            "Return friction": return_friction,
            "Additional return resistance": additional_return_resistance,
            "Drive efficiency": drive_efficiency,
            "Service factor": service_factor,
            "Curve-drag coefficient": curve_drag_coefficient,
            "Allowable shaft shear stress": allowable_shaft_shear_stress,
        }

        for label, value in numeric_values.items():
            if not math.isfinite(value):
                raise ValueError(f"{label} must be a valid number.")

        if direction not in {"up", "down"}:
            raise ValueError("Running direction must be 'up' or 'down'.")

        positive_values = {
            "Production rate": production_rate,
            "Belt width": belt_width,
            "Belt weight": belt_weight,
            "Turn ratio": turn_ratio,
            "Rail friction": rail_friction,
            "Number of tiers": tiers,
            "Tier spacing": tier_spacing,
            "Dwell time": dwell_time,
            "Sprocket radius": sprocket_radius,
            "Acceleration time": acceleration_time,
            "Allowable belt tension": allowable_tension,
            "Drive efficiency": drive_efficiency,
            "Service factor": service_factor,
            "Allowable shaft shear stress": allowable_shaft_shear_stress,
        }

        for label, value in positive_values.items():
            if value <= 0:
                raise ValueError(f"{label} must be greater than zero.")

        if int(tiers) != tiers:
            raise ValueError("Number of tiers must be a whole number.")

        tiers = int(tiers)

        if drive_efficiency > 1:
            raise ValueError("Drive efficiency must be between 0 and 1.")

        nonnegative_values = {
            "Infeed length": infeed_length,
            "Outfeed length": outfeed_length,
            "Take-up tension": take_up_tension,
            "Return length": return_length,
            "Return friction": return_friction,
            "Additional return resistance": additional_return_resistance,
            "Curve-drag coefficient": curve_drag_coefficient,
        }

        for label, value in nonnegative_values.items():
            if value < 0:
                raise ValueError(f"{label} cannot be negative.")

        g = 9.81

        inside_radius = turn_ratio * belt_width
        mean_radius = inside_radius + belt_width / 2
        circumference_per_tier = (
            inside_radius * 2 + belt_width * 2
        ) * math.pi

        helix_length = circumference_per_tier * tiers

        belt_length_infeed_to_outfeed = (
            helix_length + infeed_length + outfeed_length
        )

        if belt_length_infeed_to_outfeed <= 0:
            raise ValueError(
                "Calculated belt length from infeed to outfeed must be greater than zero."
            )

        product_mass_on_belt = (
            production_rate * dwell_time / 60
        )

        product_weight_per_meter = (
            product_mass_on_belt / belt_length_infeed_to_outfeed
        )

        moving_mass_per_meter = (
            belt_weight + product_weight_per_meter
        )

        belt_speed_m_per_min = (
            belt_length_infeed_to_outfeed / dwell_time
        )

        belt_speed_m_per_sec = belt_speed_m_per_min / 60

        helix_angle = math.atan(
            tier_spacing / (2 * math.pi * mean_radius)
        )

        friction_force = (
            rail_friction
            * moving_mass_per_meter
            * circumference_per_tier
            * g
        )

        vertical_lift_magnitude = (
            moving_mass_per_meter
            * circumference_per_tier
            * g
            * math.sin(helix_angle)
        )

        signed_vertical_force = (
            -vertical_lift_magnitude
            if direction == "down"
            else vertical_lift_magnitude
        )

        curve_drag_force = (
            moving_mass_per_meter
            * circumference_per_tier
            * g
            * curve_drag_coefficient
        )

        acceleration_force = (
            moving_mass_per_meter
            * circumference_per_tier
            * belt_speed_m_per_sec
            / acceleration_time
        )

        # Each tier is driven. The force generated in one tier therefore
        # does not accumulate into the next tier.
        spiral_force_per_tier = max(
            0.0,
            friction_force
            + signed_vertical_force
            + curve_drag_force
            + acceleration_force,
        )

        # The return belt is assumed empty and level.
        return_friction_force = (
            return_friction
            * belt_weight
            * g
            * return_length
        )

        entry_tension = (
            take_up_tension
            + return_friction_force
            + additional_return_resistance
        )

        # Return-path tension acts only on the first tier.
        # Tension is reset near zero after each driven sprocket.
        first_tier_tension = (
            entry_tension + spiral_force_per_tier
        )

        subsequent_tier_tension = spiral_force_per_tier

        maximum_tier_tension = max(
            first_tier_tension,
            subsequent_tier_tension,
        )

        drive_count = max(
            1,
            math.ceil(maximum_tier_tension / allowable_tension),
        )

        tension_per_drive_location = (
            maximum_tier_tension / drive_count
        )

        tension_utilization_percent = (
            tension_per_drive_location
            / allowable_tension
            * 100
        )

        total_running_force_across_all_tiers = (
            first_tier_tension
            + subsequent_tier_tension * max(0, tiers - 1)
        )

        total_sprocket_torque = (
            total_running_force_across_all_tiers
            * sprocket_radius
        )

        running_torque_per_drive_shaft = (
            total_sprocket_torque / drive_count
        )

        design_torque_per_drive_shaft = (
            running_torque_per_drive_shaft
            * service_factor
        )

        sprocket_circumference = (
            2 * math.pi * sprocket_radius
        )

        sprocket_rpm = (
            belt_speed_m_per_min / sprocket_circumference
        )

        angular_speed = sprocket_rpm * 2 * math.pi / 60

        power_per_drive_kw = (
            design_torque_per_drive_shaft
            * angular_speed
            / drive_efficiency
            / 1000
        )

        shaft_diameter_mm = (
            16
            * design_torque_per_drive_shaft
            * 1000
            / (
                math.pi
                * allowable_shaft_shear_stress
            )
        ) ** (1 / 3)

        return {
            "drive_count": drive_count,
            "design_torque_per_drive_nm": design_torque_per_drive_shaft,
            "power_per_drive_kw": power_per_drive_kw,
            "sprocket_rpm": sprocket_rpm,
            "minimum_shaft_diameter_mm": shaft_diameter_mm,
            "maximum_tier_tension_n": maximum_tier_tension,
            "tension_per_drive_location_n": tension_per_drive_location,
            "tension_utilization_percent": tension_utilization_percent,
            "entry_tension_n": entry_tension,
            "return_friction_force_n": return_friction_force,
            "spiral_force_per_tier_n": spiral_force_per_tier,
            "first_tier_tension_n": first_tier_tension,
            "subsequent_tier_tension_n": subsequent_tier_tension,
            "belt_speed_m_per_min": belt_speed_m_per_min,
        }


@app.route("/side-drive-sizing", methods=["POST"])
def side_drive_sizing():
    data = request.get_json(silent=True) or {}

    required_fields = [
        "direction",
        "production_rate",
        "belt_width",
        "belt_weight",
        "turn_ratio",
        "rail_friction",
        "infeed_length",
        "outfeed_length",
        "tiers",
        "tier_spacing",
        "dwell_time",
        "sprocket_radius",
        "acceleration_time",
        "allowable_tension",
        "take_up_tension",
        "return_length",
        "return_friction",
        "additional_return_resistance",
        "drive_efficiency",
        "service_factor",
        "curve_drag_coefficient",
        "allowable_shaft_shear_stress",
    ]

    missing = [
        field
        for field in required_fields
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        result = SideDriveSpiralSizingCalculator.calculate(
            direction=str(data["direction"]).strip().lower(),
            production_rate=float(data["production_rate"]),
            belt_width=float(data["belt_width"]),
            belt_weight=float(data["belt_weight"]),
            turn_ratio=float(data["turn_ratio"]),
            rail_friction=float(data["rail_friction"]),
            infeed_length=float(data["infeed_length"]),
            outfeed_length=float(data["outfeed_length"]),
            tiers=float(data["tiers"]),
            tier_spacing=float(data["tier_spacing"]),
            dwell_time=float(data["dwell_time"]),
            sprocket_radius=float(data["sprocket_radius"]),
            acceleration_time=float(data["acceleration_time"]),
            allowable_tension=float(data["allowable_tension"]),
            take_up_tension=float(data["take_up_tension"]),
            return_length=float(data["return_length"]),
            return_friction=float(data["return_friction"]),
            additional_return_resistance=float(
                data["additional_return_resistance"]
            ),
            drive_efficiency=float(data["drive_efficiency"]),
            service_factor=float(data["service_factor"]),
            curve_drag_coefficient=float(
                data["curve_drag_coefficient"]
            ),
            allowable_shaft_shear_stress=float(
                data["allowable_shaft_shear_stress"]
            ),
        )

        return jsonify({
            "success": True,
            **{
                key: (
                    value
                    if isinstance(value, int)
                    else round(value, 10)
                )
                for key, value in result.items()
            },
        })

    except (TypeError, ValueError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Side drive spiral sizing calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500



# ==========================================================
# SPIRAL DRIVE MOTOR SIZING CALCULATOR
# All torque, RPM, power and motor-selection calculations
# run only on Render.
# ==========================================================

class SpiralDriveMotorSizingCalculator:
    LBFT_PER_KGM = 0.671968975
    FT_PER_M = 3.280839895
    N_PER_LBF = 4.4482216153

    STANDARD_MOTOR_SIZES_KW = [
        0.12, 0.18, 0.25, 0.37, 0.55, 0.75,
        1.10, 1.50, 2.20, 3.00, 4.00, 5.50,
        7.50, 9.20, 11.00, 15.00, 18.50, 22.00,
        30.00, 37.00, 45.00, 55.00, 75.00, 90.00,
        110.00, 132.00, 160.00, 200.00, 250.00,
        315.00,
    ]

    @staticmethod
    def next_standard_motor(required_power_kw):
        if required_power_kw <= 0:
            return SpiralDriveMotorSizingCalculator.STANDARD_MOTOR_SIZES_KW[0]

        for motor_size in (
            SpiralDriveMotorSizingCalculator.STANDARD_MOTOR_SIZES_KW
        ):
            if motor_size >= required_power_kw:
                return motor_size

        return math.ceil(required_power_kw / 10.0) * 10.0

    @staticmethod
    def calculate(
        drum_diameter_mm,
        belt_width_mm,
        tiers,
        belt_speed_m_min,
        belt_weight_kg_m,
        product_load_kg_m,
        support_type,
        support_friction,
        driven_radius_mode,
        driven_sprocket_radius_mm,
        equivalent_belt_length_m,
        secondary_friction,
        secondary_pitch_diameter_mm,
        drum_efficiency,
        secondary_efficiency,
        drum_service_factor,
        secondary_service_factor,
        motor_rpm,
    ):
        numeric_values = {
            "drum diameter": drum_diameter_mm,
            "belt width": belt_width_mm,
            "number of tiers": tiers,
            "belt speed": belt_speed_m_min,
            "belt weight": belt_weight_kg_m,
            "product load": product_load_kg_m,
            "support friction": support_friction,
            "equivalent belt length": equivalent_belt_length_m,
            "secondary friction": secondary_friction,
            "secondary sprocket pitch diameter":
                secondary_pitch_diameter_mm,
            "drum efficiency": drum_efficiency,
            "secondary efficiency": secondary_efficiency,
            "drum service factor": drum_service_factor,
            "secondary service factor": secondary_service_factor,
            "motor RPM": motor_rpm,
        }

        for field_name, value in numeric_values.items():
            if not math.isfinite(value):
                raise ValueError(
                    f"{field_name.capitalize()} must be a finite number."
                )

        if drum_diameter_mm <= 0:
            raise ValueError(
                "Drum diameter must be greater than zero."
            )

        if belt_width_mm <= 0:
            raise ValueError(
                "Belt width must be greater than zero."
            )

        if tiers <= 0:
            raise ValueError(
                "Number of tiers must be greater than zero."
            )

        if belt_speed_m_min <= 0:
            raise ValueError(
                "Belt speed must be greater than zero."
            )

        if belt_weight_kg_m < 0 or product_load_kg_m < 0:
            raise ValueError(
                "Belt weight and product load cannot be negative."
            )

        if belt_weight_kg_m + product_load_kg_m <= 0:
            raise ValueError(
                "The combined belt and product load must be greater than zero."
            )

        if support_type not in {"plastic", "steel"}:
            raise ValueError(
                "Support rails must be plastic or steel."
            )

        if support_friction <= 0 or support_friction > 1:
            raise ValueError(
                "Support friction must be greater than 0 and no more than 1.00."
            )

        if driven_radius_mode not in {"cage", "custom"}:
            raise ValueError(
                "Invalid drum driven-radius selection."
            )

        if equivalent_belt_length_m < 0:
            raise ValueError(
                "Equivalent belt length cannot be negative."
            )

        if secondary_friction < 0 or secondary_friction > 1:
            raise ValueError(
                "Secondary friction must be between 0 and 1.00."
            )

        if secondary_pitch_diameter_mm <= 0:
            raise ValueError(
                "Secondary sprocket pitch diameter must be greater than zero."
            )

        if not 0 < drum_efficiency <= 1:
            raise ValueError(
                "Drum transmission efficiency must be greater than 0 "
                "and no more than 1.00."
            )

        if not 0 < secondary_efficiency <= 1:
            raise ValueError(
                "Secondary transmission efficiency must be greater than 0 "
                "and no more than 1.00."
            )

        if drum_service_factor < 1:
            raise ValueError(
                "Drum service factor must be at least 1.00."
            )

        if secondary_service_factor < 1:
            raise ValueError(
                "Secondary service factor must be at least 1.00."
            )

        if motor_rpm <= 0:
            raise ValueError(
                "Motor nominal speed must be greater than zero."
            )

        drum_diameter_m = drum_diameter_mm / 1000.0
        cage_radius_m = drum_diameter_m / 2.0
        belt_width_m = belt_width_mm / 1000.0
        system_radius_m = cage_radius_m + belt_width_m

        total_linear_load_kg_m = (
            belt_weight_kg_m + product_load_kg_m
        )

        total_linear_load_lb_ft = (
            total_linear_load_kg_m
            * SpiralDriveMotorSizingCalculator.LBFT_PER_KGM
        )

        system_radius_ft = (
            system_radius_m
            * SpiralDriveMotorSizingCalculator.FT_PER_M
        )

        if support_type == "steel":
            resistance_multiplier = 2.0 * math.pi
            reference_friction = 0.35
        else:
            resistance_multiplier = math.pi
            reference_friction = 0.20

        friction_correction = (
            support_friction / reference_friction
        )

        cage_pull_lbf = (
            resistance_multiplier
            * tiers
            * system_radius_ft
            * total_linear_load_lb_ft
            * friction_correction
        )

        cage_pull_n = (
            cage_pull_lbf
            * SpiralDriveMotorSizingCalculator.N_PER_LBF
        )

        if driven_radius_mode == "custom":
            if (
                driven_sprocket_radius_mm is None
                or not math.isfinite(driven_sprocket_radius_mm)
                or driven_sprocket_radius_mm <= 0
            ):
                raise ValueError(
                    "Custom driven sprocket radius must be greater than zero."
                )

            driven_radius_m = driven_sprocket_radius_mm / 1000.0
        else:
            driven_radius_m = cage_radius_m

        driven_sprocket_pull_n = (
            cage_pull_n
            * cage_radius_m
            / driven_radius_m
        )

        drum_output_torque_nm = (
            driven_sprocket_pull_n
            * driven_radius_m
        )

        cage_surface_speed_m_min = (
            belt_speed_m_min
            * cage_radius_m
            / system_radius_m
        )

        drum_rpm = (
            cage_surface_speed_m_min
            / (2.0 * math.pi * cage_radius_m)
        )

        drum_mechanical_power_kw = (
            drum_output_torque_nm
            * drum_rpm
            / 9550.0
        )

        drum_required_motor_power_kw = (
            drum_mechanical_power_kw
            / drum_efficiency
            * drum_service_factor
        )

        drum_recommended_motor_kw = (
            SpiralDriveMotorSizingCalculator.next_standard_motor(
                drum_required_motor_power_kw
            )
        )

        drum_reducer_ratio = motor_rpm / drum_rpm

        equivalent_belt_length_ft = (
            equivalent_belt_length_m
            * SpiralDriveMotorSizingCalculator.FT_PER_M
        )

        secondary_pull_lbf = (
            system_radius_ft * total_linear_load_lb_ft
            + total_linear_load_lb_ft
            * equivalent_belt_length_ft
            * secondary_friction
        )

        secondary_pull_n = (
            secondary_pull_lbf
            * SpiralDriveMotorSizingCalculator.N_PER_LBF
        )

        secondary_pitch_diameter_m = (
            secondary_pitch_diameter_mm / 1000.0
        )

        secondary_pitch_radius_m = (
            secondary_pitch_diameter_m / 2.0
        )

        secondary_output_torque_nm = (
            secondary_pull_n
            * secondary_pitch_radius_m
        )

        secondary_rpm = (
            belt_speed_m_min
            / (math.pi * secondary_pitch_diameter_m)
        )

        secondary_mechanical_power_kw = (
            secondary_output_torque_nm
            * secondary_rpm
            / 9550.0
        )

        secondary_required_motor_power_kw = (
            secondary_mechanical_power_kw
            / secondary_efficiency
            * secondary_service_factor
        )

        secondary_recommended_motor_kw = (
            SpiralDriveMotorSizingCalculator.next_standard_motor(
                secondary_required_motor_power_kw
            )
        )

        secondary_reducer_ratio = (
            motor_rpm / secondary_rpm
        )

        total_installed_power_kw = (
            drum_recommended_motor_kw
            + secondary_recommended_motor_kw
        )

        return {
            "drum": {
                "output_torque_nm": drum_output_torque_nm,
                "output_torque_knm": drum_output_torque_nm / 1000.0,
                "rpm": drum_rpm,
                "cage_pull_n": cage_pull_n,
                "driven_sprocket_pull_n": driven_sprocket_pull_n,
                "cage_surface_speed_m_min": cage_surface_speed_m_min,
                "mechanical_power_kw": drum_mechanical_power_kw,
                "required_motor_power_kw":
                    drum_required_motor_power_kw,
                "recommended_motor_kw":
                    drum_recommended_motor_kw,
                "reducer_ratio": drum_reducer_ratio,
            },
            "secondary": {
                "output_torque_nm": secondary_output_torque_nm,
                "rpm": secondary_rpm,
                "belt_pull_n": secondary_pull_n,
                "mechanical_power_kw":
                    secondary_mechanical_power_kw,
                "required_motor_power_kw":
                    secondary_required_motor_power_kw,
                "recommended_motor_kw":
                    secondary_recommended_motor_kw,
                "reducer_ratio": secondary_reducer_ratio,
            },
            "total_installed_power_kw": total_installed_power_kw,
        }


@app.route("/spiral-drive-motor-sizing", methods=["POST"])
def spiral_drive_motor_sizing():
    data = request.get_json(silent=True) or {}

    required_fields = [
        "drum_diameter_mm",
        "belt_width_mm",
        "tiers",
        "belt_speed_m_min",
        "belt_weight_kg_m",
        "product_load_kg_m",
        "support_type",
        "support_friction",
        "driven_radius_mode",
        "equivalent_belt_length_m",
        "secondary_friction",
        "secondary_pitch_diameter_mm",
        "drum_efficiency",
        "secondary_efficiency",
        "drum_service_factor",
        "secondary_service_factor",
        "motor_rpm",
    ]

    missing = [
        field
        for field in required_fields
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        driven_radius_raw = data.get(
            "driven_sprocket_radius_mm"
        )

        driven_sprocket_radius_mm = (
            None
            if driven_radius_raw in (None, "")
            else float(driven_radius_raw)
        )

        result = SpiralDriveMotorSizingCalculator.calculate(
            drum_diameter_mm=float(data["drum_diameter_mm"]),
            belt_width_mm=float(data["belt_width_mm"]),
            tiers=float(data["tiers"]),
            belt_speed_m_min=float(data["belt_speed_m_min"]),
            belt_weight_kg_m=float(data["belt_weight_kg_m"]),
            product_load_kg_m=float(data["product_load_kg_m"]),
            support_type=str(
                data["support_type"]
            ).strip().lower(),
            support_friction=float(data["support_friction"]),
            driven_radius_mode=str(
                data["driven_radius_mode"]
            ).strip().lower(),
            driven_sprocket_radius_mm=driven_sprocket_radius_mm,
            equivalent_belt_length_m=float(
                data["equivalent_belt_length_m"]
            ),
            secondary_friction=float(
                data["secondary_friction"]
            ),
            secondary_pitch_diameter_mm=float(
                data["secondary_pitch_diameter_mm"]
            ),
            drum_efficiency=float(data["drum_efficiency"]),
            secondary_efficiency=float(
                data["secondary_efficiency"]
            ),
            drum_service_factor=float(
                data["drum_service_factor"]
            ),
            secondary_service_factor=float(
                data["secondary_service_factor"]
            ),
            motor_rpm=float(data["motor_rpm"]),
        )

        return jsonify({
            "success": True,
            "drum": {
                key: round(value, 10)
                for key, value in result["drum"].items()
            },
            "secondary": {
                key: round(value, 10)
                for key, value in result["secondary"].items()
            },
            "total_installed_power_kw": round(
                result["total_installed_power_kw"],
                10,
            ),
        })

    except (TypeError, ValueError, KeyError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Spiral drive motor sizing calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


# ==========================================================
# SPIRAL CAGE LOAD & ANSI SIMPLEX CHAIN SIZING CALCULATOR
# All formulas, unit conversions and chain reference data
# run only on Render.
#
# Reference chain data: U.S. Tsubaki standard ANSI RS simplex
# roller chain. Maximum allowable loads are catalogue values,
# not minimum tensile strengths.
# ==========================================================

class CageChainSizingCalculator:
    IN_TO_M = 0.0254
    LBFT_TO_KGM = 1.4881639436
    LBF_TO_N = 4.4482216153
    GRAVITY = 9.80665

    # chain, pitch (in), maximum allowable load (lbf)
    ANSI_SIMPLEX_CHAIN_DATA = [
        {"chain": "#40-1", "pitch_in": 0.500, "allowable_load_lbf": 810},
        {"chain": "#50-1", "pitch_in": 0.625, "allowable_load_lbf": 1430},
        {"chain": "#60-1", "pitch_in": 0.750, "allowable_load_lbf": 1980},
        {"chain": "#80-1", "pitch_in": 1.000, "allowable_load_lbf": 3300},
        {"chain": "#100-1", "pitch_in": 1.250, "allowable_load_lbf": 5070},
        {"chain": "#120-1", "pitch_in": 1.500, "allowable_load_lbf": 6830},
        {"chain": "#140-1", "pitch_in": 1.750, "allowable_load_lbf": 9040},
        {"chain": "#160-1", "pitch_in": 2.000, "allowable_load_lbf": 11900},
        {"chain": "#180-1", "pitch_in": 2.250, "allowable_load_lbf": 13670},
        {"chain": "#200-1", "pitch_in": 2.500, "allowable_load_lbf": 16090},
        {"chain": "#240-1", "pitch_in": 3.000, "allowable_load_lbf": 22260},
    ]

    @staticmethod
    def length_to_m(value, unit, field_name):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{field_name} must be greater than zero.")

        if unit == "mm":
            return value / 1000.0
        if unit == "in":
            return value * CageChainSizingCalculator.IN_TO_M

        raise ValueError(f"Invalid unit for {field_name}.")

    @staticmethod
    def mass_to_kg_m(value, unit):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(
                "Total linear mass must be greater than zero."
            )

        if unit == "kg/m":
            return value
        if unit == "lb/ft":
            return value * CageChainSizingCalculator.LBFT_TO_KGM

        raise ValueError("Invalid total linear mass unit.")

    @staticmethod
    def calculate(
        drum_diameter,
        drum_diameter_unit,
        belt_width,
        belt_width_unit,
        tiers,
        total_linear_mass,
        total_linear_mass_unit,
        sprocket_pitch_diameter,
        sprocket_pitch_diameter_unit,
        service_factor,
    ):
        if (
            not math.isfinite(tiers)
            or tiers < 1
            or int(tiers) != tiers
        ):
            raise ValueError(
                "Number of tiers must be a whole number greater than zero."
            )

        if (
            not math.isfinite(service_factor)
            or service_factor < 1.0
            or service_factor > 3.0
        ):
            raise ValueError(
                "Service factor must be between 1.00 and 3.00."
            )

        drum_diameter_m = CageChainSizingCalculator.length_to_m(
            drum_diameter,
            drum_diameter_unit,
            "Drum diameter",
        )
        belt_width_m = CageChainSizingCalculator.length_to_m(
            belt_width,
            belt_width_unit,
            "Belt width",
        )
        sprocket_pitch_diameter_m = (
            CageChainSizingCalculator.length_to_m(
                sprocket_pitch_diameter,
                sprocket_pitch_diameter_unit,
                "Driven sprocket pitch diameter",
            )
        )
        total_linear_mass_kg_m = (
            CageChainSizingCalculator.mass_to_kg_m(
                total_linear_mass,
                total_linear_mass_unit,
            )
        )

        tier_count = int(tiers)

        # Outside-edge radius for a metal spiral belt.
        outside_radius_m = drum_diameter_m / 2.0 + belt_width_m

        # Total distributed belt + product weight.
        distributed_weight_n_m = (
            total_linear_mass_kg_m
            * CageChainSizingCalculator.GRAVITY
        )

        # Ashworth-style cage-load relationship using outside-edge radius.
        cage_load_n = (
            math.pi
            * tier_count
            * outside_radius_m
            * distributed_weight_n_m
        )

        cage_torque_nm = cage_load_n * outside_radius_m

        theoretical_chain_pull_n = (
            2.0 * cage_torque_nm / sprocket_pitch_diameter_m
        )

        design_chain_pull_n = (
            theoretical_chain_pull_n * service_factor
        )

        selected = None

        for chain in CageChainSizingCalculator.ANSI_SIMPLEX_CHAIN_DATA:
            allowable_load_n = (
                chain["allowable_load_lbf"]
                * CageChainSizingCalculator.LBF_TO_N
            )

            if allowable_load_n >= design_chain_pull_n:
                selected = {
                    **chain,
                    "allowable_load_n": allowable_load_n,
                }
                break

        if selected is None:
            largest = CageChainSizingCalculator.ANSI_SIMPLEX_CHAIN_DATA[-1]
            largest_allowable_n = (
                largest["allowable_load_lbf"]
                * CageChainSizingCalculator.LBF_TO_N
            )

            return {
                "recommended_chain": "No suitable simplex chain",
                "chain_pitch_in": largest["pitch_in"],
                "allowable_load_n": largest_allowable_n,
                "outside_radius_m": outside_radius_m,
                "distributed_weight_n_m": distributed_weight_n_m,
                "cage_load_n": cage_load_n,
                "cage_torque_nm": cage_torque_nm,
                "theoretical_chain_pull_n": theoretical_chain_pull_n,
                "design_chain_pull_n": design_chain_pull_n,
                "utilisation_percent": (
                    design_chain_pull_n / largest_allowable_n * 100.0
                ),
                "status": "unsuitable",
                "status_message": (
                    "The required design pull exceeds the reference "
                    "allowable load of ANSI #240-1. Consider a duplex "
                    "chain, a larger driven sprocket, or a revised drive."
                ),
            }

        utilisation_percent = (
            design_chain_pull_n
            / selected["allowable_load_n"]
            * 100.0
        )

        if utilisation_percent <= 70.0:
            status = "comfortable"
            status_message = "Comfortable preliminary selection."
        elif utilisation_percent <= 85.0:
            status = "acceptable"
            status_message = "Acceptable preliminary selection."
        else:
            status = "marginal"
            status_message = (
                "Marginal preliminary selection. Consider the next "
                "larger chain and verify the final design with the "
                "manufacturer."
            )

        return {
            "recommended_chain": selected["chain"],
            "chain_pitch_in": selected["pitch_in"],
            "allowable_load_n": selected["allowable_load_n"],
            "outside_radius_m": outside_radius_m,
            "distributed_weight_n_m": distributed_weight_n_m,
            "cage_load_n": cage_load_n,
            "cage_torque_nm": cage_torque_nm,
            "theoretical_chain_pull_n": theoretical_chain_pull_n,
            "design_chain_pull_n": design_chain_pull_n,
            "utilisation_percent": utilisation_percent,
            "status": status,
            "status_message": status_message,
        }


@app.route("/cage-chain-sizing", methods=["POST"])
def cage_chain_sizing():
    data = request.get_json(silent=True) or {}

    required_fields = [
        "drum_diameter",
        "drum_diameter_unit",
        "belt_width",
        "belt_width_unit",
        "tiers",
        "total_linear_mass",
        "total_linear_mass_unit",
        "sprocket_pitch_diameter",
        "sprocket_pitch_diameter_unit",
        "service_factor",
    ]

    missing = [
        field
        for field in required_fields
        if field not in data or data[field] in (None, "")
    ]

    if missing:
        return jsonify({
            "error": f"Missing fields: {', '.join(missing)}"
        }), 400

    try:
        result = CageChainSizingCalculator.calculate(
            drum_diameter=float(data["drum_diameter"]),
            drum_diameter_unit=str(
                data["drum_diameter_unit"]
            ).strip().lower(),
            belt_width=float(data["belt_width"]),
            belt_width_unit=str(
                data["belt_width_unit"]
            ).strip().lower(),
            tiers=float(data["tiers"]),
            total_linear_mass=float(data["total_linear_mass"]),
            total_linear_mass_unit=str(
                data["total_linear_mass_unit"]
            ).strip().lower(),
            sprocket_pitch_diameter=float(
                data["sprocket_pitch_diameter"]
            ),
            sprocket_pitch_diameter_unit=str(
                data["sprocket_pitch_diameter_unit"]
            ).strip().lower(),
            service_factor=float(data["service_factor"]),
        )

        return jsonify({
            "success": True,
            **{
                key: (
                    round(value, 10)
                    if isinstance(value, float)
                    else value
                )
                for key, value in result.items()
            },
        })

    except (TypeError, ValueError, KeyError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Cage and ANSI simplex chain sizing calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


# ==========================================================
# OVEN & FURNACE BELT TENSION CALCULATOR
# All operating tension, effective pull, sag, traction,
# and drive-torque calculations run only on Render.
# ==========================================================

OVEN_LBF_TO_N = 4.4482216152605
OVEN_FT_TO_M = 0.3048
OVEN_IN_TO_MM = 25.4
OVEN_LBFT2_TO_KGM2 = 4.88242763638
OVEN_LBF_FT_TO_NM = 1.35581794833

OVEN_DRIVE_FACTORS = {
    "metal": {
        135: 0.98,
        150: 0.84,
        165: 0.73,
        180: 0.64,
        195: 0.56,
        210: 0.50,
        225: 0.44,
        240: 0.40,
        255: 0.36,
        270: 0.32,
    },
    "lagged": {
        135: 0.32,
        150: 0.26,
        165: 0.22,
        180: 0.20,
        195: 0.15,
        210: 0.13,
        225: 0.11,
        240: 0.09,
        255: 0.08,
        270: 0.06,
    },
}


def oven_number(data, key, allow_zero=False):
    if key not in data:
        raise ValueError(f"Missing input: {key}")

    try:
        value = float(data[key])
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")

    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite")

    if allow_zero:
        if value < 0:
            raise ValueError(f"{key} cannot be negative")
    elif value <= 0:
        raise ValueError(f"{key} must be greater than zero")

    return value


def oven_catenary_tension(load_lb_per_ft, span_in, sag_in):
    return load_lb_per_ft * span_in ** 2 / (96.0 * sag_in)


def oven_catenary_sag(load_lb_per_ft, span_in, tension_lbf):
    if tension_lbf <= 0:
        raise ValueError("Tension must be greater than zero")

    return load_lb_per_ft * span_in ** 2 / (96.0 * tension_lbf)


def oven_inputs_to_imperial(data):
    unit_system = str(data.get("unit_system", "SI")).upper()

    values = {
        "belt_width_ft": oven_number(data, "belt_width"),
        "belt_weight_lb_ft2": oven_number(data, "belt_weight"),
        "product_load_lb_ft2": oven_number(
            data,
            "product_load",
            allow_zero=True,
        ),
        "drive_diameter_in": oven_number(data, "drive_diameter"),
    }

    if unit_system == "SI":
        values["belt_width_ft"] /= OVEN_FT_TO_M * 1000.0
        values["belt_weight_lb_ft2"] /= OVEN_LBFT2_TO_KGM2
        values["product_load_lb_ft2"] /= OVEN_LBFT2_TO_KGM2
        values["drive_diameter_in"] /= OVEN_IN_TO_MM
    elif unit_system != "IMPERIAL":
        raise ValueError("unit_system must be SI or Imperial")

    mode = str(data.get("mode", "")).strip().lower()

    if mode == "high":
        values.update({
            "first_span_in": oven_number(
                data,
                "first_unsupported_span",
            ),
            "desired_sag_in": oven_number(data, "desired_sag"),
            "loading_length_ft": oven_number(
                data,
                "loading_length",
                allow_zero=True,
            ),
            "loading_mu": oven_number(data, "loading_mu"),
            "preheat_length_ft": oven_number(
                data,
                "preheat_length",
                allow_zero=True,
            ),
            "preheat_mu": oven_number(data, "preheat_mu"),
            "hot_length_ft": oven_number(
                data,
                "hot_length",
                allow_zero=True,
            ),
            "hot_mu": oven_number(data, "hot_mu"),
        })

        if unit_system == "SI":
            values["first_span_in"] /= OVEN_IN_TO_MM
            values["desired_sag_in"] /= OVEN_IN_TO_MM
            values["loading_length_ft"] /= OVEN_FT_TO_M
            values["preheat_length_ft"] /= OVEN_FT_TO_M
            values["hot_length_ft"] /= OVEN_FT_TO_M

    elif mode == "low":
        values.update({
            "conveyor_length_ft": oven_number(
                data,
                "conveyor_length",
            ),
            "carry_mu": oven_number(data, "carry_mu"),
            "return_mu": oven_number(data, "return_mu"),
            "carrying_spacing_in": oven_number(
                data,
                "carrying_support_spacing",
            ),
            "return_spacing_in": oven_number(
                data,
                "return_support_spacing",
            ),
        })

        if unit_system == "SI":
            values["conveyor_length_ft"] /= OVEN_FT_TO_M
            values["carrying_spacing_in"] /= OVEN_IN_TO_MM
            values["return_spacing_in"] /= OVEN_IN_TO_MM

    else:
        raise ValueError("mode must be high or low")

    for key in (
        "loading_mu",
        "preheat_mu",
        "hot_mu",
        "carry_mu",
        "return_mu",
    ):
        if key in values and values[key] > 1.0:
            raise ValueError(f"{key} cannot exceed 1.00")

    return unit_system, mode, values


def oven_force(value_lbf, unit_system):
    if unit_system == "SI":
        return value_lbf * OVEN_LBF_TO_N

    return value_lbf


def oven_torque(value_lbft, unit_system):
    if unit_system == "SI":
        return value_lbft * OVEN_LBF_FT_TO_NM

    return value_lbft


def oven_sag(value_in, unit_system):
    if unit_system == "SI":
        return value_in * OVEN_IN_TO_MM

    return value_in


def oven_per_width(value_lbf_per_ft, unit_system):
    if unit_system == "SI":
        return value_lbf_per_ft * OVEN_LBF_TO_N / OVEN_FT_TO_M

    return value_lbf_per_ft


@app.route("/oven-furnace-belt-tension", methods=["POST"])
def oven_furnace_belt_tension():
    data = request.get_json(silent=True) or {}

    try:
        unit_system, mode, values = oven_inputs_to_imperial(data)

        per_width_unit = (
            "N/m"
            if unit_system == "SI"
            else "lbf/ft"
        )

        belt_linear = (
            values["belt_weight_lb_ft2"]
            * values["belt_width_ft"]
        )
        product_linear = (
            values["product_load_lb_ft2"]
            * values["belt_width_ft"]
        )
        loaded_linear = belt_linear + product_linear
        radius_ft = values["drive_diameter_in"] / 24.0

        if mode == "high":
            initial_tension = oven_catenary_tension(
                belt_linear,
                values["first_span_in"],
                values["desired_sag_in"],
            )

            loading_friction = (
                values["loading_length_ft"]
                * loaded_linear
                * values["loading_mu"]
            )
            preheat_friction = (
                values["preheat_length_ft"]
                * loaded_linear
                * values["preheat_mu"]
            )
            hot_friction = (
                values["hot_length_ft"]
                * loaded_linear
                * values["hot_mu"]
            )

            effective_pull = (
                loading_friction
                + preheat_friction
                + hot_friction
            )
            critical_tension = initial_tension + effective_pull
            torque = effective_pull * radius_ft

            return jsonify({
                "mode": "high",
                "unit_system": unit_system,
                "required_torque": oven_torque(
                    torque,
                    unit_system,
                ),
                "effective_drive_pull": oven_force(
                    effective_pull,
                    unit_system,
                ),
                "main_tension": oven_force(
                    critical_tension,
                    unit_system,
                ),
                "details": {
                    "initial_tension": {
                        "label": "Initial first-span tension",
                        "value": oven_per_width(
                            initial_tension
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                    "loading_friction": {
                        "label": "Loading-zone friction",
                        "value": oven_per_width(
                            loading_friction
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                    "preheat_friction": {
                        "label": "Preheat-zone friction",
                        "value": oven_per_width(
                            preheat_friction
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                    "hot_friction": {
                        "label": "Hot-zone friction",
                        "value": oven_per_width(
                            hot_friction
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                    "effective_pull_per_width": {
                        "label": "Effective pull per belt width",
                        "value": oven_per_width(
                            effective_pull
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                    "critical_tension_per_width": {
                        "label": "Critical tension per belt width",
                        "value": oven_per_width(
                            critical_tension
                            / values["belt_width_ft"],
                            unit_system,
                        ),
                        "unit": per_width_unit,
                    },
                },
            })

        pulley_face = str(
            data.get("pulley_face", "")
        ).strip().lower()
        wrap_angle = int(oven_number(data, "wrap_angle"))

        if pulley_face not in OVEN_DRIVE_FACTORS:
            raise ValueError(
                "pulley_face must be metal or lagged"
            )

        if wrap_angle not in OVEN_DRIVE_FACTORS[pulley_face]:
            raise ValueError("Unsupported wrap angle")

        return_friction = (
            values["conveyor_length_ft"]
            * belt_linear
            * values["return_mu"]
        )
        carrying_friction = (
            values["conveyor_length_ft"]
            * loaded_linear
            * values["carry_mu"]
        )
        effective_pull = return_friction + carrying_friction

        drive_factor = OVEN_DRIVE_FACTORS[
            pulley_face
        ][wrap_angle]
        back_tension = drive_factor * effective_pull
        minimum_drive_tension = effective_pull + back_tension
        charge_end_tension = back_tension + return_friction

        return_sag = oven_catenary_sag(
            belt_linear,
            values["return_spacing_in"],
            back_tension,
        )
        loaded_sag = oven_catenary_sag(
            loaded_linear,
            values["carrying_spacing_in"],
            charge_end_tension,
        )

        torque = effective_pull * radius_ft

        return jsonify({
            "mode": "low",
            "unit_system": unit_system,
            "required_torque": oven_torque(
                torque,
                unit_system,
            ),
            "effective_drive_pull": oven_force(
                effective_pull,
                unit_system,
            ),
            "main_tension": oven_force(
                minimum_drive_tension,
                unit_system,
            ),
            "back_tension": oven_force(
                back_tension,
                unit_system,
            ),
            "charge_end_tension": oven_force(
                charge_end_tension,
                unit_system,
            ),
            "return_sag": oven_sag(
                return_sag,
                unit_system,
            ),
            "loaded_sag": oven_sag(
                loaded_sag,
                unit_system,
            ),
            "drive_factor": drive_factor,
            "details": {
                "return_friction": {
                    "label": "Return-run friction",
                    "value": oven_per_width(
                        return_friction
                        / values["belt_width_ft"],
                        unit_system,
                    ),
                    "unit": per_width_unit,
                },
                "carrying_friction": {
                    "label": "Carrying-run friction",
                    "value": oven_per_width(
                        carrying_friction
                        / values["belt_width_ft"],
                        unit_system,
                    ),
                    "unit": per_width_unit,
                },
                "effective_pull_per_width": {
                    "label": "Effective pull per belt width",
                    "value": oven_per_width(
                        effective_pull
                        / values["belt_width_ft"],
                        unit_system,
                    ),
                    "unit": per_width_unit,
                },
                "back_tension_per_width": {
                    "label": "Back tension per belt width",
                    "value": oven_per_width(
                        back_tension
                        / values["belt_width_ft"],
                        unit_system,
                    ),
                    "unit": per_width_unit,
                },
                "drive_tension_per_width": {
                    "label": "Drive tension per belt width",
                    "value": oven_per_width(
                        minimum_drive_tension
                        / values["belt_width_ft"],
                        unit_system,
                    ),
                    "unit": per_width_unit,
                },
                "drive_factor": {
                    "label": "Pulley traction factor",
                    "value": drive_factor,
                    "unit": "",
                },
            },
        })

    except (TypeError, ValueError, KeyError) as ex:
        return jsonify({"error": str(ex)}), 400

    except Exception:
        app.logger.exception(
            "Oven and furnace belt tension calculation failed."
        )
        return jsonify({
            "error": "The server could not complete the calculation."
        }), 500


# ==========================================================
# TECHNICAL QUESTION FORM
#
# Receives the "Ask a Technical Question" form from
# technical-question.html and emails it (with up to 2 photos)
# through Resend.
#
# Render Environment variables:
#   RESEND_API_KEY      (required) API key from resend.com
#   TECH_QUESTION_TO    (required) inbox that receives the questions
#   TECH_QUESTION_FROM  (optional) sender shown in the email.
#                       Default: BELTPRO Website <onboarding@resend.dev>
#                       After verifying your domain in Resend, use
#                       an address on that domain.
# ==========================================================

TECH_QUESTION_MAX_PHOTOS = 2
TECH_QUESTION_MAX_PHOTO_BYTES = 5 * 1024 * 1024
TECH_QUESTION_MIN_LENGTH = 15
TECH_QUESTION_MAX_LENGTH = 4000
TECH_QUESTION_RATE_LIMIT = 5             # submissions per IP...
TECH_QUESTION_RATE_WINDOW = 15 * 60      # ...per 15 minutes

TECH_QUESTION_LANGUAGES = {
    "pt": "🇧🇷 Português",
    "en": "🇺🇸 Inglês",
    "es": "🇪🇸 Espanhol",
    "it": "🇮🇹 Italiano",
}

TECH_QUESTION_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
TECH_QUESTION_PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")
TECH_QUESTION_COUNTRY_RE = re.compile(r"^[a-z]{2}$")

_tech_question_hits = {}
_tech_question_lock = threading.Lock()


def _tech_question_error(code, status=400):
    return jsonify({"ok": False, "error": code}), status


def _tech_question_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _tech_question_rate_limited(ip):
    now = time.time()

    with _tech_question_lock:
        recent = [
            t for t in _tech_question_hits.get(ip, [])
            if now - t < TECH_QUESTION_RATE_WINDOW
        ]

        if len(recent) >= TECH_QUESTION_RATE_LIMIT:
            _tech_question_hits[ip] = recent
            return True

        recent.append(now)
        _tech_question_hits[ip] = recent

        # Keep the memory table small.
        if len(_tech_question_hits) > 2000:
            for key in list(_tech_question_hits.keys()):
                if not any(
                    now - t < TECH_QUESTION_RATE_WINDOW
                    for t in _tech_question_hits[key]
                ):
                    del _tech_question_hits[key]

        return False


def _tech_question_detect_image(head):
    """Identifies the real image type from the file bytes."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[4:8] == b"ftyp" and head[8:12] in (
        b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"
    ):
        return "heic"
    return None


def _tech_question_flag(country_code):
    if not country_code or not TECH_QUESTION_COUNTRY_RE.match(country_code):
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("a")) for c in country_code)


def _tech_question_now_text():
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/Sao_Paulo"))
        return now.strftime("%d/%m/%Y %H:%M") + " (horário de Brasília)"
    except Exception:
        return datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M") + " (UTC)"


def _send_resend_email(payload):
    api_key = os.environ.get("RESEND_API_KEY", "")

    if not api_key:
        raise RuntimeError("RESEND_API_KEY environment variable is not configured.")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "beltpro-spiral-tension-api/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as ex:
        detail = ex.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Resend returned HTTP {ex.code}: {detail}")


@app.errorhandler(413)
def request_too_large(_error):
    # Triggered by MAX_CONTENT_LENGTH (photos too large).
    return jsonify({"ok": False, "error": "photo_too_large"}), 413


@app.route("/technical-question", methods=["POST"])
def technical_question():
    form = request.form

    # Honeypot: real visitors never fill this hidden field.
    # Pretend success so bots don't learn they were blocked.
    if form.get("website", "").strip():
        return jsonify({"ok": True})

    recipient = os.environ.get("TECH_QUESTION_TO", "").strip()

    if not recipient or not os.environ.get("RESEND_API_KEY"):
        app.logger.error(
            "Technical question form is not configured: "
            "set RESEND_API_KEY and TECH_QUESTION_TO on Render."
        )
        return _tech_question_error("not_configured", 503)

    question = form.get("question", "").strip()
    name = form.get("name", "").strip()[:120]
    email = form.get("email", "").strip()
    phone = form.get("phone", "").strip()
    phone_country = form.get("phone_country", "").strip().lower()
    lang = form.get("lang", "en").strip().lower()
    consent = form.get("consent", "").strip().lower()
    page = form.get("page", "").strip()[:300]

    if lang not in TECH_QUESTION_LANGUAGES:
        lang = "en"

    if not question:
        return _tech_question_error("question_required")
    if len(question) < TECH_QUESTION_MIN_LENGTH:
        return _tech_question_error("question_too_short")
    if len(question) > TECH_QUESTION_MAX_LENGTH:
        question = question[:TECH_QUESTION_MAX_LENGTH]

    if len(email) > 160 or not TECH_QUESTION_EMAIL_RE.match(email):
        return _tech_question_error("invalid_email")

    if not TECH_QUESTION_PHONE_RE.match(phone):
        return _tech_question_error("invalid_phone")

    if not TECH_QUESTION_COUNTRY_RE.match(phone_country):
        phone_country = ""

    if consent != "yes":
        return _tech_question_error("consent_required")

    if not (
        page.startswith("https://www.beltpro.com.br/")
        or page.startswith("https://beltpro.com.br/")
    ):
        page = ""

    # ---------- Photos ----------
    uploads = [f for f in request.files.getlist("photos") if f and f.filename]

    if len(uploads) > TECH_QUESTION_MAX_PHOTOS:
        return _tech_question_error("too_many_photos")

    attachments = []

    for index, upload in enumerate(uploads, start=1):
        content = upload.read(TECH_QUESTION_MAX_PHOTO_BYTES + 1)

        if len(content) > TECH_QUESTION_MAX_PHOTO_BYTES:
            return _tech_question_error("photo_too_large")

        extension = _tech_question_detect_image(content[:16])

        if extension is None:
            return _tech_question_error("invalid_photo_type")

        attachments.append({
            "filename": f"foto-{index}.{extension}",
            "content": base64.b64encode(content).decode("ascii"),
        })

    # ---------- Rate limit (only counts valid submissions) ----------
    if _tech_question_rate_limited(_tech_question_client_ip()):
        return _tech_question_error("rate_limited", 429)

    # ---------- Build the email ----------
    whatsapp_digits = phone.lstrip("+")
    whatsapp_link = f"https://wa.me/{whatsapp_digits}"
    flag = _tech_question_flag(phone_country)
    country_text = f"{flag} {phone_country.upper()}".strip() if phone_country else ""
    language_text = TECH_QUESTION_LANGUAGES[lang]
    received_at = _tech_question_now_text()

    sender_label = name or email
    subject = f"Dúvida técnica – {sender_label}"
    subject = re.sub(r"[\r\n]+", " ", subject)[:150]

    e = html_escape
    question_html = e(question).replace("\n", "<br>")

    rows = [
        ("Nome / Empresa", e(name) if name else "<em>não informado</em>"),
        ("E-mail", f'<a href="mailto:{e(email)}">{e(email)}</a>'),
        (
            "Telefone / WhatsApp",
            f'{e(country_text)} {e(phone)} &nbsp;'
            f'<a href="{e(whatsapp_link)}" '
            f'style="display:inline-block;padding:4px 10px;border-radius:6px;'
            f'background:#16a34a;color:#ffffff;text-decoration:none;font-weight:700;">'
            f'Abrir no WhatsApp</a>',
        ),
        ("Idioma do cliente", e(language_text)),
        ("Fotos anexadas", str(len(attachments))),
        ("Recebido em", e(received_at)),
    ]

    if page:
        rows.append(("Página", f'<a href="{e(page)}">{e(page)}</a>'))

    rows_html = "".join(
        f'<tr><td style="padding:8px 12px;border-bottom:1px solid #dbe4ee;'
        f'color:#5f6b7a;font-weight:700;white-space:nowrap;vertical-align:top;">{label}</td>'
        f'<td style="padding:8px 12px;border-bottom:1px solid #dbe4ee;color:#172033;">{value}</td></tr>'
        for label, value in rows
    )

    html_body = f"""
<div style="font-family:Arial,Helvetica,sans-serif;max-width:680px;margin:0 auto;color:#172033;">
  <div style="background:#082f49;color:#ffffff;padding:18px 22px;border-radius:10px 10px 0 0;">
    <div style="font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:#38bdf8;font-weight:700;">BELTPRO · Site</div>
    <div style="font-size:20px;font-weight:700;margin-top:4px;">Nova dúvida técnica</div>
  </div>
  <div style="border:1px solid #dbe4ee;border-top:0;padding:20px 22px;border-radius:0 0 10px 10px;">
    <div style="font-weight:700;color:#082f49;margin-bottom:8px;">Dúvida</div>
    <div style="background:#f4f8fb;border-left:4px solid #f97316;padding:14px 16px;border-radius:6px;line-height:1.55;">{question_html}</div>
    <table style="width:100%;border-collapse:collapse;margin-top:18px;font-size:14px;">{rows_html}</table>
    <p style="margin-top:18px;font-size:13px;color:#5f6b7a;">
      Para responder por e-mail, basta clicar em <strong>Responder</strong>: a resposta vai direto para o cliente.
    </p>
  </div>
</div>
"""

    text_lines = [
        "Nova dúvida técnica (site BELTPRO)",
        "",
        "DÚVIDA:",
        question,
        "",
        f"Nome / Empresa: {name or 'não informado'}",
        f"E-mail: {email}",
        f"Telefone / WhatsApp: {country_text} {phone}".replace("  ", " "),
        f"WhatsApp: {whatsapp_link}",
        f"Idioma do cliente: {language_text}",
        f"Fotos anexadas: {len(attachments)}",
        f"Recebido em: {received_at}",
    ]
    if page:
        text_lines.append(f"Página: {page}")

    payload = {
        "from": os.environ.get(
            "TECH_QUESTION_FROM",
            "BELTPRO Website <onboarding@resend.dev>",
        ),
        "to": [recipient],
        "reply_to": email,
        "subject": subject,
        "html": html_body,
        "text": "\n".join(text_lines),
    }

    if attachments:
        payload["attachments"] = attachments

    try:
        _send_resend_email(payload)
    except Exception:
        app.logger.exception("Technical question email could not be sent.")
        return _tech_question_error("email_failed", 502)

    return jsonify({"ok": True})


@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
