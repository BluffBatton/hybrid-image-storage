// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {AccessControl} from "@openzeppelin/contracts/access/AccessControl.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";

/// @title CacheAuditRegistry
/// @notice On-chain audit registry for ML demand forecasts and caching recommendations.
/// @dev Independent of ImageRegistry and AccessPayment by design.
///      Trust boundary: existence of the referenced imageId in the off-chain catalog and
///      scientific accuracy of predictions are trusted to the authorized ORACLE_ROLE.
///      On-chain publication proves origin, timestamp, model version, input/report hashes,
///      and immutability of the published record, not correctness of the forecast itself.
contract CacheAuditRegistry is AccessControl, Pausable {
    /// @notice Role authorized to trigger emergency pause and unpause.
    bytes32 public constant PAUSER_ROLE = keccak256("PAUSER_ROLE");

    /// @notice Role exclusively held by the single active oracle allowed to publish audits.
    bytes32 public constant ORACLE_ROLE = keccak256("ORACLE_ROLE");

    /// @notice Fixed-point scaling factor for predictedRequestsScaled (2 decimal places).
    uint16 public constant PREDICTION_SCALE = 100;

    /// @notice Maximum allowed byte length of an off-chain report URI or CID.
    uint16 public constant MAX_REPORT_URI_LENGTH = 256;

    /// @notice Input payload submitted by the oracle for a single image audit report.
    struct AuditInput {
        uint256 imageId;
        bytes32 modelVersion;
        bytes32 inputDataHash;
        bytes32 reportHash;
        uint64 periodStart;
        uint64 periodEnd;
        uint32 predictedRequestsScaled;
        bool shouldCache;
        string reportURI;
    }

    /// @notice Immutable on-chain audit record linked to an off-chain JSON report.
    struct AuditRecord {
        uint256 imageId;
        bytes32 modelVersion;
        bytes32 inputDataHash;
        bytes32 reportHash;
        uint64 periodStart;
        uint64 periodEnd;
        uint32 predictedRequestsScaled;
        bool shouldCache;
        address oracle;
        uint64 publishedAt;
        string reportURI;
    }

    uint256 private _nextAuditId = 1;
    address private _activeOracle;
    mapping(bytes32 => bool) private _knownModels;
    mapping(uint256 => AuditRecord) private _audits;
    mapping(bytes32 => uint256) private _auditIdsByHash;

    /// @notice Emitted once when a modelVersion is observed for the first time.
    /// @param modelVersion Identifier of the registered ML model version.
    event ModelVersionRegistered(bytes32 indexed modelVersion);

    /// @notice Emitted when an authorized oracle publishes a new immutable audit record.
    /// @param auditId Assigned sequential audit identifier (starting from 1).
    /// @param imageId Target image identifier covered by this report.
    /// @param modelVersion ML model version that produced the prediction.
    /// @param inputDataHash SHA-256 hash of the model input feature snapshot.
    /// @param reportHash Unique SHA-256 hash of the full off-chain JSON report.
    /// @param predictedRequestsScaled Predicted daily requests multiplied by PREDICTION_SCALE.
    /// @param shouldCache Caching recommendation produced for the image.
    /// @param oracle Address of the oracle account that published the record.
    event AuditPublished(
        uint256 indexed auditId,
        uint256 indexed imageId,
        bytes32 indexed modelVersion,
        bytes32 inputDataHash,
        bytes32 reportHash,
        uint32 predictedRequestsScaled,
        bool shouldCache,
        address oracle
    );

    /// @notice Emitted when DEFAULT_ADMIN_ROLE atomically replaces the active oracle.
    /// @param previousOracle Former oracle address whose ORACLE_ROLE was revoked.
    /// @param newOracle New active oracle address granted ORACLE_ROLE.
    /// @param admin Administrator address that performed the replacement.
    event OracleReplaced(
        address indexed previousOracle,
        address indexed newOracle,
        address indexed admin
    );

    /// @notice Thrown when a zero address is provided for a required role or oracle.
    error InvalidAddress();

    /// @notice Thrown when any required field of AuditInput fails validation.
    error InvalidReport();

    /// @notice Thrown when an audit with the given reportHash has already been published.
    /// @param reportHash Duplicate report SHA-256 hash.
    error DuplicateReport(bytes32 reportHash);

    /// @notice Thrown when querying an audit identifier that does not exist.
    /// @param auditId Unknown audit identifier.
    error AuditNotFound(uint256 auditId);

    /// @notice Thrown when attempting to replace the oracle with the current active address.
    /// @param oracle Current active oracle address.
    error SameOracleAddress(address oracle);

    /// @notice Thrown when attempting to manage ORACLE_ROLE via generic AccessControl functions.
    error UseOracleManagementFunctions();

    /// @notice Deploys CacheAuditRegistry with admin, pauser, and a single initial active oracle.
    /// @param admin Address granted DEFAULT_ADMIN_ROLE.
    /// @param pauser Address granted PAUSER_ROLE.
    /// @param initialOracle Initial active oracle address granted ORACLE_ROLE.
    constructor(address admin, address pauser, address initialOracle) {
        if (admin == address(0) || pauser == address(0) || initialOracle == address(0)) {
            revert InvalidAddress();
        }
        _grantRole(DEFAULT_ADMIN_ROLE, admin);
        _grantRole(PAUSER_ROLE, pauser);
        _grantRole(ORACLE_ROLE, initialOracle);
        _activeOracle = initialOracle;
    }

    /// @notice Publishes an immutable audit record for a single image forecast and off-chain report.
    /// @dev Restricted to ORACLE_ROLE while unpaused. Does not restrict future forecast periods;
    ///      only enforces periodStart > 0 and periodStart < periodEnd. Zero forecast values and
    ///      shouldCache == false are valid model outcomes.
    /// @param data Structured audit input containing model result, version, hashes, and period.
    /// @return auditId Newly assigned sequential audit identifier starting from 1.
    function publishAudit(
        AuditInput calldata data
    ) external whenNotPaused onlyRole(ORACLE_ROLE) returns (uint256 auditId) {
        bytes32 modelVersion = data.modelVersion;
        bytes32 reportHash = data.reportHash;
        uint256 uriLength = bytes(data.reportURI).length;
        if (
            data.imageId == 0 ||
            modelVersion == bytes32(0) ||
            data.inputDataHash == bytes32(0) ||
            reportHash == bytes32(0) ||
            uriLength == 0 ||
            uriLength > MAX_REPORT_URI_LENGTH ||
            data.periodStart == 0 ||
            data.periodStart >= data.periodEnd
        ) {
            revert InvalidReport();
        }
        if (_auditIdsByHash[reportHash] != 0) {
            revert DuplicateReport(reportHash);
        }

        if (!_knownModels[modelVersion]) {
            _knownModels[modelVersion] = true;
            emit ModelVersionRegistered(modelVersion);
        }

        auditId = _nextAuditId;
        _nextAuditId = auditId + 1;

        _audits[auditId] = AuditRecord({
            imageId: data.imageId,
            modelVersion: modelVersion,
            inputDataHash: data.inputDataHash,
            reportHash: reportHash,
            periodStart: data.periodStart,
            periodEnd: data.periodEnd,
            predictedRequestsScaled: data.predictedRequestsScaled,
            shouldCache: data.shouldCache,
            oracle: msg.sender,
            publishedAt: uint64(block.timestamp),
            reportURI: data.reportURI
        });
        _auditIdsByHash[reportHash] = auditId;

        emit AuditPublished(
            auditId,
            data.imageId,
            modelVersion,
            data.inputDataHash,
            reportHash,
            data.predictedRequestsScaled,
            data.shouldCache,
            msg.sender
        );
    }

    /// @notice Atomically revokes ORACLE_ROLE from the current oracle and grants it to newOracle.
    /// @dev Restricted to DEFAULT_ADMIN_ROLE. Remains callable during emergency pause so an
    ///      administrator can rotate a compromised key before resuming publication.
    /// @param newOracle Non-zero replacement address distinct from the current active oracle.
    function replaceOracle(address newOracle) external onlyRole(DEFAULT_ADMIN_ROLE) {
        if (newOracle == address(0)) {
            revert InvalidAddress();
        }
        address previousOracle = _activeOracle;
        if (newOracle == previousOracle) {
            revert SameOracleAddress(newOracle);
        }

        _revokeRole(ORACLE_ROLE, previousOracle);
        _grantRole(ORACLE_ROLE, newOracle);
        _activeOracle = newOracle;

        emit OracleReplaced(previousOracle, newOracle, msg.sender);
    }

    /// @notice Pauses audit publication in an emergency.
    /// @dev Restricted to PAUSER_ROLE; replaceOracle and view functions remain available.
    function pause() external onlyRole(PAUSER_ROLE) {
        _pause();
    }

    /// @notice Resumes audit publication after an emergency pause.
    /// @dev Restricted to PAUSER_ROLE.
    function unpause() external onlyRole(PAUSER_ROLE) {
        _unpause();
    }

    /// @notice Blocks direct granting of ORACLE_ROLE to preserve the single active oracle invariant.
    /// @inheritdoc AccessControl
    function grantRole(bytes32 role, address account) public override {
        if (role == ORACLE_ROLE) {
            revert UseOracleManagementFunctions();
        }
        super.grantRole(role, account);
    }

    /// @notice Blocks direct revocation of ORACLE_ROLE to preserve the single active oracle invariant.
    /// @inheritdoc AccessControl
    function revokeRole(bytes32 role, address account) public override {
        if (role == ORACLE_ROLE) {
            revert UseOracleManagementFunctions();
        }
        super.revokeRole(role, account);
    }

    /// @notice Blocks renouncing ORACLE_ROLE so the system cannot be left without an active oracle.
    /// @inheritdoc AccessControl
    function renounceRole(bytes32 role, address callerConfirmation) public override {
        if (role == ORACLE_ROLE) {
            revert UseOracleManagementFunctions();
        }
        super.renounceRole(role, callerConfirmation);
    }

    /// @notice Returns the immutable audit record for a given audit identifier.
    /// @param auditId Sequential audit identifier (starting from 1).
    /// @return Stored AuditRecord struct.
    function getAudit(uint256 auditId) external view returns (AuditRecord memory) {
        if (auditId == 0 || auditId >= _nextAuditId) {
            revert AuditNotFound(auditId);
        }
        return _audits[auditId];
    }

    /// @notice Looks up the audit identifier associated with a report SHA-256 hash.
    /// @param reportHash SHA-256 hash of the off-chain report.
    /// @return Audit identifier if published, or 0 if not found.
    function getAuditId(bytes32 reportHash) external view returns (uint256) {
        return _auditIdsByHash[reportHash];
    }

    /// @notice Checks whether a modelVersion has been registered by at least one audit record.
    /// @param modelVersion Model version identifier.
    /// @return True if the model version is known.
    function isModelRegistered(bytes32 modelVersion) external view returns (bool) {
        return _knownModels[modelVersion];
    }

    /// @notice Returns the sole currently active oracle address.
    /// @return Address holding ORACLE_ROLE.
    function activeOracle() external view returns (address) {
        return _activeOracle;
    }

    /// @notice Returns the total number of published audit records.
    /// @return Count of stored AuditRecord entries.
    function totalAudits() external view returns (uint256) {
        return _nextAuditId - 1;
    }
}
